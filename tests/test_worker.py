"""Worker tests. The end-to-end case runs the real MCP client against the local TapNow stand-in."""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import tapnow_mcp  # noqa: E402
import tapnow_worker  # noqa: E402
from mock_tapnow import FIXTURE, Server  # noqa: E402

TOOLS = FIXTURE["tools"]


class FakeJob(dict):
    def __init__(self, fields):
        super().__init__(fields)
        self.ticks = []
        self.cancelled = False

    def progress(self, frac=None, stage=None):
        self.ticks.append((frac, stage))

    def raise_if_cancelled(self):
        if self.cancelled:
            raise RuntimeError("cancelled")


class Scripted:
    def __init__(self, tools=None, handler=None):
        self._tools = tools if tools is not None else TOOLS
        self.handler = handler or (lambda name, arguments: {})
        self.calls = []

    def list_tools(self):
        return self._tools

    def call(self, name, arguments):
        stored = json.loads(json.dumps(arguments))
        self.calls.append((name, stored))
        return self.handler(name, stored)

    def names(self):
        return [name for name, _ in self.calls]


class FakeResponse(io.BytesIO):
    def __init__(self, payload, status=200):
        super().__init__(payload)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.image = self.root / "shot.png"
        self.image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        self.addCleanup(self.tmp.cleanup)

    def job(self, **fields):
        base = {
            "out_dir": str(self.root / "out"),
            "prompt": "keep the building, make the sky overcast",
            "model": "seedream-5-pro",
            "resolution": "2K",
            "aspect_ratio": "16:9",
            "count": 1,
            "image": str(self.image),
        }
        base.update(fields)
        return FakeJob(base)

    def generate(self, client, **fields):
        job = self.job(**fields)
        result = tapnow_worker.Jobs(job, client, sleep=lambda _seconds: None).image()
        return job, client, result

    def test_rejects_a_bad_model_pair_before_calling_tapnow(self):
        client = Scripted()
        with self.assertRaisesRegex(ValueError, "Seedream 5.0 Pro accepts 1K or 2K"):
            self.generate(client, resolution="3K")
        with self.assertRaisesRegex(ValueError, "Seedream 5.0 Lite accepts 2K or 3K"):
            self.generate(client, model="seedream-5-lite", resolution="1K")
        with self.assertRaisesRegex(ValueError, "at most 10 reference images"):
            extras = []
            for index in range(10):
                path = self.root / f"ref-{index}.png"
                path.write_bytes(b"\x89PNG\r\n\x1a\nx")
                extras.append(str(path))
            self.generate(client, images=extras)
        self.assertEqual(client.calls, [])

    def test_requires_a_prompt_and_a_snapshot(self):
        client = Scripted()
        with self.assertRaisesRegex(ValueError, "Write a prompt"):
            self.generate(client, prompt="  ")
        with self.assertRaisesRegex(ValueError, "Viewport Snapshot"):
            self.generate(client, image="")
        self.assertEqual(client.calls, [])

    def test_zero_balance_stops_before_upload(self):
        def handler(name, arguments):
            if name == "get_tapies_balance":
                return {"spendable": 0}
            raise AssertionError(name)

        client = Scripted(handler=handler)
        with self.assertRaises(tapnow_mcp.InsufficientCredits) as caught:
            self.generate(client)
        self.assertIn("no Tapies", str(caught.exception))
        self.assertEqual(client.names(), ["get_tapies_balance"])

    def test_estimate_stops_before_create(self):
        uploaded = {"image_id": "img-1"}

        def handler(name, arguments):
            if name == "get_tapies_balance":
                return {"spendable": 3}
            if name == "upload_image":
                return uploaded
            if name == "estimate_generation_cost":
                return {"covered": False, "tapies": 8, "balance": 3}
            raise AssertionError(name)

        client = Scripted(handler=handler)
        with self.assertRaises(tapnow_mcp.InsufficientCredits) as caught:
            self.generate(client)
        self.assertIn("about 8 Tapies", str(caught.exception))
        self.assertNotIn("create_image", client.names())

    def test_binds_reference_ids_to_the_live_argument_name(self):
        tools = json.loads(json.dumps(TOOLS))
        create = next(tool for tool in tools if tool["name"] == "create_image")
        create["inputSchema"]["properties"]["image_ids"] = create["inputSchema"]["properties"].pop("reference_image_ids")

        def handler(name, arguments):
            if name == "get_tapies_balance":
                return {"spendable": 10}
            if name == "upload_image":
                return {"image_id": "img-live"}
            if name == "estimate_generation_cost":
                return {"covered": True}
            if name == "create_image":
                return {"node_ids": ["n1"], "project_id": "p1"}
            if name == "get_production_result":
                return {"status": "done", "items": [{"status": "done", "media_type": "image",
                                                    "media_url": "https://cdn.tapnow.ai/out.png"}]}
            raise AssertionError(name)

        opened = []

        def opener(request, timeout=None):
            opened.append(request.full_url)
            return FakeResponse(b"\x89PNG\r\n\x1a\nfile")

        client = Scripted(tools=tools, handler=handler)
        job = self.job()
        result = tapnow_worker.Jobs(job, client, sleep=lambda _s: None, opener=opener).image()
        create_args = next(arguments for name, arguments in client.calls if name == "create_image")
        self.assertEqual(create_args["image_ids"], ["img-live"])
        self.assertNotIn("reference_image_ids", create_args)
        self.assertTrue(result["image_paths"][0].endswith(".png"))
        self.assertTrue(opened[0].startswith("https://cdn.tapnow.ai/"))

    def test_a_url_only_upload_tool_does_not_publish_the_screenshot(self):
        tools = json.loads(json.dumps(TOOLS))
        upload = next(tool for tool in tools if tool["name"] == "upload_image")
        properties = upload["inputSchema"]["properties"]
        for key in ("local_file", "image_file"):
            properties.pop(key, None)
        client = Scripted(tools=tools)
        with self.assertRaisesRegex(RuntimeError, "will not publish your screenshot"):
            self.generate(client)
        self.assertNotIn("upload_image", client.names())

    def test_a_shell_upload_command_is_not_run(self):
        def handler(name, arguments):
            if name == "get_tapies_balance":
                return {"spendable": 10}
            if name == "upload_image":
                return {"command": "curl -T shot.png https://uploads.example/x"}
            raise AssertionError(name)

        client = Scripted(handler=handler)
        with self.assertRaisesRegex(RuntimeError, "was not run"):
            self.generate(client)

    def test_timeout_tells_you_the_job_may_still_finish(self):
        def handler(name, arguments):
            if name == "get_tapies_balance":
                return {"spendable": 10}
            if name == "upload_image":
                return {"image_id": "img-1", "project_id": "p1"}
            if name == "estimate_generation_cost":
                return {"covered": True}
            if name == "create_image":
                return {"node_ids": ["n1"], "project_id": "p1", "project_url": "https://app.tapnow.ai/canvas/p1"}
            if name == "get_production_result":
                return {"status": "generating", "items": [{"status": "generating"}]}
            raise AssertionError(name)

        client = Scripted(handler=handler)
        job = self.job()
        with self.assertRaises(tapnow_worker.GenerationTimeout) as caught:
            tapnow_worker.Jobs(job, client, sleep=lambda _s: None, task_timeout=0).image()
        message = str(caught.exception)
        self.assertIn("still generating", message)
        self.assertIn("https://app.tapnow.ai/canvas/p1", message)
        self.assertIn("spend Tapies again", message)
        self.assertEqual(client.names().count("create_image"), 1)

    def test_failed_generation_includes_the_server_reason(self):
        def handler(name, arguments):
            if name == "get_tapies_balance":
                return {"spendable": 10}
            if name == "upload_image":
                return {"image_id": "img-1"}
            if name == "estimate_generation_cost":
                return {"covered": True}
            if name == "create_image":
                return {"node_ids": ["n1"], "project_id": "p1"}
            if name == "get_production_result":
                return {"status": "done", "items": [{"status": "failed", "error": "blocked by a safety check"}]}
            raise AssertionError(name)

        with self.assertRaisesRegex(RuntimeError, "safety check"):
            self.generate(Scripted(handler=handler))

    def test_refuses_an_untrusted_download_host(self):
        with self.assertRaisesRegex(ValueError, "unexpected host"):
            tapnow_worker._allowed_url("https://evil.example/a.png", purpose="download")
        with self.assertRaisesRegex(ValueError, "unexpected host"):
            tapnow_worker._allowed_url("http://cdn.tapnow.ai/a.png", purpose="download")
        self.assertTrue(tapnow_worker._allowed_url("https://cdn.tapnow.ai/a.png", purpose="download"))

    def test_login_and_status(self):
        job = FakeJob({})
        with mock.patch.object(tapnow_worker.tapnow_auth, "access_token", return_value="token") as access:
            text = tapnow_worker.Jobs(job).login()["text"]
        access.assert_called_once()
        self.assertEqual(text, "Signed in to TapNow")

        with mock.patch.object(tapnow_worker.tapnow_auth, "signed_in", return_value=False):
            self.assertIn("Sign-in required", tapnow_worker.Jobs(FakeJob({})).status()["text"])

        class Balance:
            def __init__(self, *args, **kwargs):
                pass

            def call(self, name, arguments):
                return {"wallet": {"available": 12, "total": 20}}

        with mock.patch.object(tapnow_worker.tapnow_auth, "signed_in", return_value=True), \
                mock.patch.object(tapnow_worker, "Client", Balance):
            self.assertEqual(tapnow_worker.Jobs(FakeJob({})).status()["text"], "Signed in to TapNow · 12 Tapies")

    def _until_image(self, handler, tools=None, opener=None):
        if opener is None:
            def opener(request, timeout=None):
                return FakeResponse(b"\x89PNG\r\n\x1a\nfile")

        def wrapped(name, arguments):
            if name == "get_tapies_balance":
                return {"spendable": 10}
            if name == "estimate_generation_cost":
                return {"covered": True}
            if name == "get_production_result":
                return {"status": "done", "items": [{"status": "done", "media_type": "image",
                                                    "media_url": "https://cdn.tapnow.ai/a.png"}]}
            return handler(name, arguments)

        job = self.job()
        client = Scripted(tools=tools, handler=wrapped)
        result = tapnow_worker.Jobs(job, client, sleep=lambda _s: None, opener=opener).image()
        return job, client, result

    def test_local_file_object_sends_name_and_size(self):
        seen = {}

        def handler(name, arguments):
            if name == "upload_image":
                seen["args"] = arguments
                return {"image_id": "img-1"}
            if name == "create_image":
                return {"node_ids": ["n1"], "project_id": "p1"}
            raise AssertionError(name)

        _job, _client, _result = self._until_image(handler)
        local = seen["args"]["local_file"]
        self.assertEqual(local, {"file_name": "shot.png", "file_size": self.image.stat().st_size})
        self.assertNotIn(str(self.image), json.dumps(seen["args"]))

    def test_local_file_object_includes_mime_when_the_schema_asks(self):
        tools = json.loads(json.dumps(TOOLS))
        local = next(tool for tool in tools if tool["name"] == "upload_image")
        local["inputSchema"]["properties"]["local_file"]["properties"]["mime_type"] = {"type": "string"}
        seen = {}

        def handler(name, arguments):
            if name == "upload_image":
                seen["args"] = arguments
                return {"image_id": "img-1"}
            if name == "create_image":
                return {"node_ids": ["n1"], "project_id": "p1"}
            raise AssertionError(name)

        self._until_image(handler, tools=tools)
        self.assertEqual(seen["args"]["local_file"]["mime_type"], "image/png")
        self.assertEqual(set(seen["args"]["local_file"]), {"file_name", "file_size", "mime_type"})

    def test_local_file_string_schema_sends_the_path(self):
        tools = json.loads(json.dumps(TOOLS))
        properties = next(tool for tool in tools if tool["name"] == "upload_image")["inputSchema"]["properties"]
        properties["local_file"] = {"type": "string"}
        properties["filename"] = {"type": "string"}
        properties["content_type"] = {"type": "string"}
        properties["size_bytes"] = {"type": "integer"}
        seen = {}

        def handler(name, arguments):
            if name == "upload_image":
                seen["args"] = arguments
                return {"image_id": "img-1"}
            if name == "create_image":
                return {"node_ids": ["n1"], "project_id": "p1"}
            raise AssertionError(name)

        self._until_image(handler, tools=tools)
        self.assertEqual(seen["args"]["local_file"], str(self.image))
        self.assertEqual(seen["args"]["filename"], "shot.png")
        self.assertEqual(seen["args"]["content_type"], "image/png")
        self.assertEqual(seen["args"]["size_bytes"], self.image.stat().st_size)

    def test_nested_upload_address_uses_method_and_headers_and_hides_tokens(self):
        secret = "Bearer SUPERSECRETTOKEN"
        sent = []

        def handler(name, arguments):
            if name == "upload_image" and "upload_id" in arguments:
                return {"status": "ready"}
            if name == "upload_image":
                return {"upload": {
                    "url": "http://127.0.0.1/put?X-Amz-Signature=SUPERSECRETTOKEN",
                    "upload_id": "up-ref",
                    "method": "POST",
                    "headers": {"Authorization": secret, "Content-Type": "image/webp"},
                }}
            if name == "create_image":
                return {"node_ids": ["n1"], "project_id": "p1"}
            raise AssertionError(name)

        def opener(request, timeout=None):
            sent.append(request)
            if request.get_method() == "POST":
                return FakeResponse(b"")
            return FakeResponse(b"\x89PNG\r\n\x1a\nfile")

        job, _client, _result = self._until_image(handler, opener=opener)
        self.assertEqual(sent[0].get_method(), "POST")
        self.assertEqual(sent[0].get_header("Authorization"), secret)
        self.assertEqual(sent[0].get_header("Content-type"), "image/webp")
        create = next(arguments for name, arguments in _client.calls if name == "create_image")
        self.assertEqual(create["reference_image_ids"], ["up-ref"])
        logged = " ".join(stage for _frac, stage in job.ticks if isinstance(stage, str))
        self.assertIn("TapNow upload response", logged)
        self.assertIn("Authorization=<redacted>", logged)
        self.assertIn("url(http://127.0.0.1)", logged)
        self.assertNotIn("SUPERSECRETTOKEN", logged)

    def test_a_refused_upload_reports_the_response_shape_without_the_secret(self):
        def handler(name, arguments):
            if name == "upload_image":
                return {"token": "SUPERSECRETTOKEN", "count": 1}
            raise AssertionError(name)

        with self.assertRaises(RuntimeError) as caught:
            self._until_image(handler)
        message = str(caught.exception)
        self.assertIn("Response shape:", message)
        self.assertIn("token=<redacted>", message)
        self.assertIn("count:int", message)
        self.assertNotIn("SUPERSECRETTOKEN", message)

    def test_end_to_end_against_the_mock_server(self):
        server = Server().start()
        self.addCleanup(server.close)
        server.state.generating_polls = 1
        client = tapnow_mcp.Client(token="good-token", resource=server.url)
        _job, _client, result = self.generate(client)
        self.assertTrue(Path(result["image_paths"][0]).read_bytes().startswith(b"\x89PNG"))
        self.assertEqual(result["project_url"], "https://app.tapnow.ai/canvas/proj-1")
        create = next(arguments for name, arguments in server.state.calls if name == "create_image")
        self.assertEqual(create["model"], "seedream-5-pro")
        self.assertEqual(create["resolution"], "2K")
        self.assertEqual(create["aspect_ratio"], "16:9")
        self.assertEqual(create["count"], 1)
        self.assertEqual(create["reference_image_ids"], ["img-up-1"])
        started = next(arguments for name, arguments in server.state.calls if name == "upload_image")
        self.assertEqual(started["local_file"], {"file_name": "shot.png", "file_size": self.image.stat().st_size})
        self.assertNotIn(str(self.image), json.dumps(started))
        self.assertTrue(server.state.uploads[0].startswith(b"\x89PNG"))
        names = [name for name, _ in server.state.calls]
        self.assertLess(names.index("upload_image"), names.index("create_image"))
        self.assertLess(names.index("create_image"), names.index("get_production_result"))
        self.assertEqual(names.count("create_image"), 1)
        self.assertGreaterEqual(server.state.polls, 2)


if __name__ == "__main__":
    unittest.main()
