"""MCP client tests against a local stand-in for TapNow. No network calls leave the machine.

    python -m unittest discover -s tests
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import tapnow_auth  # noqa: E402
import tapnow_mcp  # noqa: E402
from mock_tapnow import Server  # noqa: E402


class McpClientTests(unittest.TestCase):
    def setUp(self):
        self.server = Server().start()
        self.addCleanup(self.server.close)

    def client(self, token="good-token"):
        client = tapnow_mcp.Client(token=token, resource=self.server.url)
        client._initialized = True
        return client

    def test_initialize_lists_tools_and_sends_the_protocol_header(self):
        client = tapnow_mcp.Client(token="good-token", resource=self.server.url)
        tools = client.list_tools()
        names = [tool["name"] for tool in tools]
        self.assertIn("create_image", names)
        self.assertIn("upload_image", names)
        self.assertIn("get_production_result", names)
        header = self.server.state.headers[0]
        self.assertEqual(header.get("mcp-protocol-version"), tapnow_mcp.PROTOCOL_VERSION)
        self.assertEqual(header.get("authorization"), "Bearer good-token")
        self.assertEqual(self.server.state.calls[0][0], "initialize")
        self.assertEqual(self.server.state.calls[1][0], "tools/list")

    def test_tool_call_returns_structured_content(self):
        balance = self.client().call("get_tapies_balance", {})
        self.assertEqual(balance["spendable"], 40)

    def test_event_stream_answers_are_read(self):
        self.server.state.sse = True
        balance = self.client().call("get_tapies_balance", {})
        self.assertEqual(balance["wallet"]["available"], 40)

    def test_invalid_token_is_refreshed_once(self):
        seen = []

        def fake_token(tick, rejected=None, interactive=True):
            seen.append(rejected)
            return "good-token"

        client = self.client(token="stale")
        with mock.patch.object(tapnow_auth, "access_token", fake_token):
            self.assertEqual(client.call("get_tapies_balance", {})["spendable"], 40)
        self.assertEqual(seen, ["stale"])

    def test_a_second_refusal_is_an_auth_failure(self):
        self.server.state.reject_all = True
        client = self.client(token="stale")
        with mock.patch.object(tapnow_auth, "access_token", return_value="still-stale"):
            with self.assertRaises(tapnow_auth.SignInRequired) as caught:
                client.call("get_tapies_balance", {})
        self.assertIn("refused the sign-in", str(caught.exception))
        self.assertIn("TapNow Sign In", str(caught.exception))

    def test_unavailable_is_retried(self):
        self.server.state.unavailable = 2
        with mock.patch.object(tapnow_mcp.time, "sleep"):
            balance = self.client().call("get_tapies_balance", {})
        self.assertEqual(balance["spendable"], 40)
        self.assertEqual(self.server.state.unavailable, 0)

    def test_not_enough_tapies_is_a_credit_error(self):
        self.server.state.create_error = "Not enough Tapies to generate this image"
        with self.assertRaises(tapnow_mcp.InsufficientCredits) as caught:
            self.client().call("create_image", {
                "prompt": "a lantern", "model": "seedream-5-pro", "aspect_ratio": "16:9",
                "resolution": "2K", "count": 1, "reference_image_ids": ["img-1"],
            })
        message = str(caught.exception)
        self.assertIn("not have enough Tapies", message)
        self.assertIn("Manage Tapies", message)
        self.assertIn("Not enough Tapies", message)

    def test_pro_on_a_free_plan_names_lite(self):
        self.server.state.create_error = "seedream-5-pro requires a paid plan; free accounts can use seedream-5-lite only"
        with self.assertRaises(tapnow_mcp.InsufficientCredits) as caught:
            self.client().call("create_image", {
                "prompt": "a lantern", "model": "seedream-5-pro", "aspect_ratio": "16:9",
                "resolution": "2K", "count": 1, "reference_image_ids": ["img-1"],
            })
        self.assertIn("Seedream 5.0 Lite", str(caught.exception))

    def test_an_unknown_tool_says_the_server_does_not_offer_it(self):
        with self.assertRaises(tapnow_mcp.ToolUnavailable) as caught:
            self.client().call("create_hero_image", {})
        self.assertIn("create_hero_image", str(caught.exception))

    def test_an_unexpected_argument_is_the_server_reason(self):
        with self.assertRaises(tapnow_mcp.ToolError) as caught:
            self.client().call("get_tapies_balance", {"extra": 1})
        self.assertIn("unexpected argument extra", str(caught.exception))

    def test_reply_ignores_a_different_event(self):
        payload = b'data: {"jsonrpc":"2.0","id":4,"result":{"no":true}}\n\ndata: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}\n\n'
        self.assertEqual(tapnow_mcp._reply("text/event-stream", payload, 7)["result"], {"ok": True})


if __name__ == "__main__":
    unittest.main()
