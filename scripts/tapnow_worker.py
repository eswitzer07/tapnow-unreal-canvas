"""Unreal Canvas worker for TapNow Seedream image-to-image.

Jobs (the worker spec maps each service schema to one): ``image`` (a viewport snapshot, plus optional extra
references, through TapNow's ``create_image``), ``login`` and ``status``. Generation goes through TapNow's hosted
MCP server, so it spends the signed-in account's Tapies. BytePlus and fal are not called.

Tool argument names come from the server's ``tools/list`` when the job runs. The names below are the ones TapNow's
public connector listing describes; if the live schema uses a different name for the same input, that name is used
instead. A name this extension does not recognize fails the job before anything is uploaded or generated.

Stdlib only. ``_worker_host`` comes from Unreal Canvas on PYTHONPATH.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import tapnow_auth
from tapnow_mcp import Client, InsufficientCredits, NetworkError, ToolError, ToolUnavailable

POLL_SECONDS = 5
TASK_TIMEOUT = 10 * 60
NETWORK_PATIENCE = 120
MAX_PROMPT = 4000
MAX_BYTES = 20_000_000
# Hosts TapNow's own pages and file CDN have used. A download on any other host is refused.
TRUSTED_DOWNLOAD_SUFFIXES = (".tapnow.ai", ".tapnow.media", ".tapnow.art", ".tapnow.tv", ".tapnow.top")
# Exact hosts TapNow uses for signed upload/download links (no subdomains).
TRUSTED_EXACT_HOSTS = ("storage.googleapis.com",)
MODELS = {
    "seedream-5-pro": {
        "label": "Seedream 5.0 Pro",
        "resolutions": ("1K", "2K"),
        "default_resolution": "2K",
        "max_references": 10,
    },
    "seedream-5-lite": {
        "label": "Seedream 5.0 Lite",
        "resolutions": ("2K", "3K"),
        "default_resolution": "2K",
        "max_references": 14,
    },
}
ASPECT_RATIOS = ("1:1", "4:3", "3:4", "16:9", "9:16", "3:2", "2:3", "21:9")
REFERENCE_KEYS = ("reference_image_ids", "reference_images", "image_ids", "images", "image_id")
LOCAL_FILE_KEYS = ("local_file", "path", "file_path", "filepath")
UPLOAD_ID_KEYS = ("upload_id",)
FILENAME_KEYS = ("filename", "file_name")
CONTENT_TYPE_KEYS = ("content_type", "mime_type", "mime")
SIZE_KEYS = ("size_bytes", "size")
DATA_KEYS = ("image_file", "content_base64", "data", "base64")
IMAGE_ID_KEYS = ("image_id", "media_id", "file_id")
UPLOAD_URL_KEYS = ("upload_url", "put_url", "upload_address", "presigned_url", "signed_url")
GENERIC_URL_KEYS = ("url", "address", "href")
UPLOAD_HEADER_KEYS = ("upload_headers", "headers")
_SECRET_KEY_PARTS = ("token", "secret", "signature", "authorization", "password", "credential", "cookie", "session")
DONE_STATES = {"done", "succeeded", "success", "completed", "complete"}
FAILED_STATES = {"failed", "error", "canceled", "cancelled"}


class _TrustedRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _allowed_url(newurl, purpose="download")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener():
    return build_opener(_TrustedRedirect).open


class GenerationTimeout(RuntimeError):
    """Polling ended while TapNow was still generating. The cloud job may still finish."""


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _paths(value) -> list[Path]:
    """Canvas renders an input as a path, a list of paths, or a JSON list in a string."""
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    items = value if isinstance(value, list) else [value]
    return [Path(item) for item in items if isinstance(item, str) and item.strip() and "{{" not in item]


def _first(properties: dict, names: tuple[str, ...]) -> str | None:
    for name in names:
        if name in properties:
            return name
    return None


def _state(value: dict) -> str:
    return _text(value.get("status") or value.get("state")).lower()


def _allowed_url(url: str, *, purpose: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.username or not host:
        raise ValueError(f"TapNow returned a {purpose} link this extension will not open")
    if host == "127.0.0.1" and parts.scheme == "http":
        return url
    trusted = host == "tapnow.ai" or host in TRUSTED_EXACT_HOSTS or any(host.endswith(suffix) for suffix in TRUSTED_DOWNLOAD_SUFFIXES)
    extra = [item.strip().lower() for item in os_extra_hosts() if item.strip()]
    trusted = trusted or any(host == item.lstrip(".") or host.endswith(item if item.startswith(".") else "." + item)
                             for item in extra)
    if parts.scheme != "https" or not trusted:
        raise ValueError(
            f"TapNow returned a {purpose} link on an unexpected host ({host}). "
            "The file was not downloaded. Open the result on your TapNow canvas, or set "
            "TAPNOW_DOWNLOAD_HOST_SUFFIXES to that host's suffix if you trust it.")
    return url


def os_extra_hosts() -> list[str]:
    import os
    return os.environ.get("TAPNOW_DOWNLOAD_HOST_SUFFIXES", "").split(",")


def _image_type(path: Path) -> str:
    with path.open("rb") as stream:
        head = stream.read(12)
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(head) >= 12 and head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError(f"{path.name} is not a PNG, JPEG or WebP image. TapNow Seedream needs one of those.")


def _image_suffix(path: Path) -> str:
    kind = _image_type(path)
    return {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}[kind]


def _enum_allows(prop: dict, value: str, label: str) -> None:
    allowed = prop.get("enum")
    if isinstance(allowed, list) and allowed and value not in allowed:
        shown = ", ".join(str(item) for item in allowed)
        raise ValueError(f"This TapNow account does not offer {label} {value}. It offers: {shown}")


class Jobs:
    def __init__(self, job, client: Client | None = None, *, sleep=time.sleep, opener=None,
                 task_timeout: float = TASK_TIMEOUT):
        self.job = job
        self.client = client or Client(self.tick)
        self.sleep = sleep
        self.opener = opener or _opener()
        self.task_timeout = task_timeout
        self._tools: list[dict] | None = None
        self.project_url = ""

    def tick(self, message: str, frac: float = 0.0) -> None:
        # Canvas 0.21 forwards only worker stages that carry a fraction, so every stage carries one.
        self.job.progress(frac, message)

    def tools(self) -> dict[str, dict]:
        if self._tools is None:
            self._tools = self.client.list_tools()
        found = {}
        for tool in self._tools:
            name = tool.get("name")
            if isinstance(name, str):
                found[name] = (tool.get("inputSchema") or {}).get("properties") or {}
        return found

    def require_tool(self, name: str) -> dict:
        properties = self.tools().get(name)
        if properties is None:
            raise ToolUnavailable(
                f"TapNow is not offering {name} to this sign-in, so Seedream cannot run. "
                "Run the TapNow Sign In card, then try again.")
        return properties

    def image(self) -> dict:
        job = self.job
        prompt = _text(job.get("prompt"))
        if not prompt:
            raise ValueError("Write a prompt for TapNow Seedream")
        if len(prompt) > MAX_PROMPT:
            raise ValueError(f"TapNow Seedream takes a prompt of up to {MAX_PROMPT} characters; this one has {len(prompt)}")
        model = _text(job.get("model")) or "seedream-5-pro"
        if model not in MODELS:
            raise ValueError("Choose seedream-5-pro or seedream-5-lite")
        spec = MODELS[model]
        resolution = _text(job.get("resolution")).upper() or spec["default_resolution"]
        if resolution not in spec["resolutions"]:
            choices = " or ".join(spec["resolutions"])
            raise ValueError(f"{spec['label']} accepts {choices} resolution, not {resolution}")
        aspect = _text(job.get("aspect_ratio")) or "16:9"
        if aspect not in ASPECT_RATIOS:
            raise ValueError("Aspect ratio must be one of " + ", ".join(ASPECT_RATIOS))
        try:
            count = int(float(job.get("count"))) if job.get("count") not in (None, "") else 1
        except (TypeError, ValueError):
            raise ValueError("Images must be a whole number from 1 to 4") from None
        if not 1 <= count <= 4:
            raise ValueError("TapNow Seedream can make 1 to 4 images at a time")

        paths = self._image_paths()
        if not paths:
            raise ValueError("Connect a Viewport Snapshot image. Use Toolbox > Viewport Snapshot, not Viewport Render.")
        if len(paths) > spec["max_references"]:
            raise ValueError(f"{spec['label']} accepts at most {spec['max_references']} reference images; "
                             f"this card has {len(paths)}")
        for path in paths:
            if not path.is_file():
                raise ValueError(f"Connect an image ({path.name} is not a file)")
            if path.stat().st_size > MAX_BYTES:
                raise ValueError(f"{path.name} is larger than {MAX_BYTES // 1_000_000} MB")
            _image_type(path)

        create_props = self.require_tool("create_image")
        upload_props = self.require_tool("upload_image")
        self._check_choice(create_props, "model", model, spec["label"])
        self._check_choice(create_props, "resolution", resolution, "resolution")
        self._check_choice(create_props, "aspect_ratio", aspect, "aspect ratio")
        reference_key = _first(create_props, REFERENCE_KEYS)
        if reference_key is None:
            names = ", ".join(sorted(create_props)) or "none"
            raise RuntimeError(
                "TapNow create_image has no reference-image argument this extension recognizes "
                f"({names}). Generation was not started and no Tapies were spent.")
        if "prompt" not in create_props and "text" not in create_props:
            raise RuntimeError("TapNow create_image has no prompt argument this extension recognizes. "
                               "Generation was not started.")
        if "model" not in create_props:
            raise RuntimeError(
                "This TapNow server does not let the client choose a model, so Seedream cannot be selected. "
                "Generation was not started.")
        self.require_tool("get_production_result")
        if _first(upload_props, LOCAL_FILE_KEYS + DATA_KEYS) is None:
            raise RuntimeError(
                "TapNow upload_image on this account only accepts a public image URL, not a local viewport file. "
                "This extension will not publish your screenshot. Generation was not started.")

        self._refuse_empty_balance()
        self.tick("Uploading the viewport image to TapNow", 0.05)
        image_ids = [self.upload_image(upload_props, path) for path in paths]
        project_id = getattr(self, "_upload_project", None)
        arguments = self._create_arguments(create_props, prompt, model, resolution, aspect, count,
                                           reference_key, image_ids)
        self._estimate(arguments)
        self.tick(f"Starting {spec['label']}", 0.2)
        try:
            created = self.client.call("create_image", arguments)
        except NetworkError:
            raise NetworkError(
                "Could not reach TapNow to start Seedream. If TapNow started the generation anyway, it may still "
                "spend Tapies. Check your TapNow canvas before running this card again.") from None
        node_ids = created.get("node_ids") or created.get("nodeIds") or []
        if isinstance(node_ids, str):
            node_ids = [node_ids]
        node_ids = [item for item in node_ids if isinstance(item, str) and item]
        if not node_ids:
            raise RuntimeError("TapNow did not return a generation to wait for. Check your TapNow canvas; "
                               "if a generation started, it may still spend Tapies.")
        project_id = created.get("project_id") or created.get("projectId") or project_id
        self.project_url = _text(created.get("project_url") or created.get("projectUrl"))
        if self.project_url:
            self.tick("Seedream is generating on your TapNow canvas", 0.3)
        result = self.wait(node_ids, project_id)
        urls = self._done_urls(result)
        if not urls:
            where = f" Open {self.project_url}." if self.project_url else " Open your TapNow canvas."
            raise RuntimeError("TapNow finished without an image to download." + where)
        self.tick("Downloading the image", 0.92)
        paths_out = [str(self.fetch(url, f"tapnow-{index + 1}.png")) for index, url in enumerate(urls)]
        return {"image_paths": paths_out, "project_url": self.project_url, "node_ids": node_ids}

    def _image_paths(self) -> list[Path]:
        found: list[Path] = []
        seen: set[Path] = set()
        for key in ("image", "reference_2", "reference_3", "reference_4", "references", "images"):
            for path in _paths(self.job.get(key)):
                resolved = path
                if resolved in seen:
                    continue
                seen.add(resolved)
                found.append(resolved)
        return found

    def _check_choice(self, properties: dict, key: str, value: str, label: str) -> None:
        if key in properties:
            _enum_allows(properties[key] if isinstance(properties[key], dict) else {}, value, label)

    def _refuse_empty_balance(self) -> None:
        if "get_tapies_balance" not in self.tools():
            return
        self.tick("Checking TapNow Tapies", 0.02)
        try:
            balance = self.client.call("get_tapies_balance", {})
        except (ToolError, ToolUnavailable):
            return
        amount = _balance_amount(balance)
        if amount == 0:
            raise InsufficientCredits(
                "This TapNow account has no Tapies to spend. Check Manage Tapies & plans in TapNow, then run the card again.")

    def _estimate(self, arguments: dict) -> None:
        properties = self.tools().get("estimate_generation_cost")
        if properties is None:
            return
        payload = {}
        if "tool" in properties:
            payload["tool"] = "create_image"
        if "name" in properties and "tool" not in properties:
            payload["name"] = "create_image"
        if "arguments" in properties:
            payload["arguments"] = arguments
        elif "args" in properties:
            payload["args"] = arguments
        if not payload:
            return
        self.tick("Checking the Tapies this generation costs", 0.16)
        try:
            estimate = self.client.call("estimate_generation_cost", payload)
        except InsufficientCredits:
            raise
        except (ToolError, ToolUnavailable, NetworkError):
            return
        if estimate.get("covered") is False or estimate.get("can_afford") is False or estimate.get("sufficient") is False:
            cost = estimate.get("tapies") or estimate.get("cost") or estimate.get("estimated_tapies")
            balance = estimate.get("balance") or estimate.get("available")
            detail = ""
            if cost is not None and balance is not None:
                detail = f" It costs about {cost} Tapies and the balance is {balance}."
            raise InsufficientCredits(
                "This TapNow account does not have enough Tapies for this Seedream generation." + detail +
                " Check Manage Tapies & plans in TapNow. Nothing was generated.")

    def _create_arguments(self, properties, prompt, model, resolution, aspect, count, reference_key, image_ids) -> dict:
        arguments = {}
        prompt_key = "prompt" if "prompt" in properties else "text"
        arguments[prompt_key] = prompt
        arguments["model"] = model
        if "resolution" in properties:
            arguments["resolution"] = resolution
        if "aspect_ratio" in properties:
            arguments["aspect_ratio"] = aspect
        if "count" in properties:
            arguments["count"] = count
        prop = properties.get(reference_key) or {}
        if prop.get("type") == "string" or (prop.get("type") != "array" and "items" not in prop and reference_key.endswith("image_id")):
            if len(image_ids) != 1:
                raise ValueError("This TapNow account accepts one reference image on create_image. Disconnect the extra references.")
            arguments[reference_key] = image_ids[0]
        else:
            arguments[reference_key] = image_ids
        return arguments

    def upload_image(self, properties: dict, path: Path) -> str:
        content_type = _image_type(path)
        arguments = {}
        local_key = _first(properties, LOCAL_FILE_KEYS)
        if local_key:
            arguments[local_key] = _local_file_value(properties.get(local_key) or {}, path, content_type)
        else:
            import base64
            data_key = _first(properties, DATA_KEYS)
            arguments[data_key] = base64.standard_b64encode(path.read_bytes()).decode("ascii")
        # Top-level name, type, and size fields are separate from an object-shaped local_file.
        if not isinstance(arguments.get(local_key), dict):
            filename_key = _first(properties, FILENAME_KEYS)
            if filename_key:
                arguments[filename_key] = path.name
            type_key = _first(properties, CONTENT_TYPE_KEYS)
            if type_key:
                arguments[type_key] = content_type
            size_key = _first(properties, SIZE_KEYS)
            if size_key:
                arguments[size_key] = path.stat().st_size
        started = self.client.call("upload_image", arguments)
        self._log_upload("TapNow upload response", started)
        instructions = _upload_instructions(started)
        if instructions["url"]:
            self._put(instructions["url"], path, instructions)
            upload_id = instructions["upload_id"]
            if not upload_id:
                image_id = _pick(started, IMAGE_ID_KEYS)
                if image_id:
                    self._remember_project(started)
                    return str(image_id)
                raise RuntimeError(
                    "TapNow returned an upload address but no upload id or image id. Nothing was generated. "
                    f"Response shape: {response_shape(started)}")
            finish_key = _first(properties, UPLOAD_ID_KEYS) or "upload_id"
            finished = self.client.call("upload_image", {finish_key: str(upload_id)})
            self._log_upload("TapNow upload finish response", finished)
            image_id = _pick(finished, IMAGE_ID_KEYS) or _pick(finished, UPLOAD_ID_KEYS) or upload_id
            if not image_id:
                raise RuntimeError(
                    "TapNow did not return an image id after the upload. Nothing was generated. "
                    f"Response shape: {response_shape(finished)}")
            self._remember_project(finished)
            self._remember_project(started)
            return str(image_id)
        if _text(started.get("command") or started.get("shell")):
            raise RuntimeError(
                "TapNow asked this computer to run a shell command to upload the viewport image. "
                "The command was not run, and no generation was started. "
                f"Response shape: {response_shape(started)}")
        image_id = _pick(started, IMAGE_ID_KEYS)
        if image_id:
            self._remember_project(started)
            return str(image_id)
        raise RuntimeError(
            "TapNow did not return an image id or an upload URL for the viewport image. Nothing was generated. "
            f"Response shape: {response_shape(started)}")

    def _log_upload(self, label: str, payload: dict) -> None:
        self.tick(f"{label} {response_shape(payload)}", 0.1)

    def _remember_project(self, payload: dict) -> None:
        project = payload.get("project_id") or payload.get("projectId")
        if isinstance(project, str) and project:
            self._upload_project = project
        url = payload.get("project_url") or payload.get("projectUrl")
        if isinstance(url, str) and url and not self.project_url:
            self.project_url = url

    def _put(self, url: str, path: Path, instructions: dict) -> None:
        url = _allowed_url(url, purpose="upload")
        method = instructions.get("method") or "PUT"
        if method not in ("PUT", "POST"):
            raise RuntimeError(
                f"TapNow returned upload method {method}, which this extension will not perform. Nothing was generated.")
        headers = dict(instructions.get("headers") or {})
        if not any(key.lower() == "content-type" for key in headers):
            headers["Content-Type"] = instructions.get("content_type") or _image_type(path)
        data = path.read_bytes()
        for key in list(headers):
            if key.lower() == "content-length":
                del headers[key]
        headers["Content-Length"] = str(len(data))
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener(request, timeout=120) as response:
                status = getattr(response, "status", 200)
                if not 200 <= status < 300:
                    raise RuntimeError(f"Uploading the image to TapNow failed (HTTP {status})")
        except ValueError:
            raise
        except (URLError, OSError, TimeoutError):
            raise NetworkError("Could not upload the viewport image to TapNow. Nothing was generated.") from None

    def wait(self, node_ids: list[str], project_id) -> dict:
        properties = self.require_tool("get_production_result")
        deadline = time.monotonic() + self.task_timeout
        while True:
            self.job.raise_if_cancelled()
            arguments = {}
            if "node_ids" in properties:
                arguments["node_ids"] = node_ids
            elif "node_id" in properties:
                arguments["node_id"] = node_ids[0]
            else:
                raise RuntimeError("TapNow get_production_result has no node id argument this extension recognizes. "
                                   "The generation may still be running on your TapNow canvas.")
            if "project_id" in properties:
                if not project_id:
                    where = f" Open {self.project_url}." if self.project_url else ""
                    raise RuntimeError("TapNow did not return a project id, so the finished image cannot be collected."
                                       + where)
                arguments["project_id"] = project_id
            if "wait_seconds" in properties:
                arguments["wait_seconds"] = 15
            result = self.patient("get_production_result", arguments)
            finished = _finished_items(result)
            if finished is not None:
                failed = [item for item in finished if _state(item) in FAILED_STATES]
                done = [item for item in finished if _state(item) in DONE_STATES]
                if failed and not done:
                    reason = "; ".join(_text(item.get("error") or item.get("message") or item.get("reason"))
                                       for item in failed)
                    where = f" Open {self.project_url}." if self.project_url else ""
                    detail = f" TapNow said: {reason}." if reason else ""
                    raise RuntimeError("TapNow Seedream failed." + detail + where)
                return result
            if time.monotonic() >= deadline:
                minutes = max(1, int(self.task_timeout // 60))
                where = f" It may still finish on your TapNow canvas ({self.project_url})." if self.project_url \
                    else " It may still finish on your TapNow canvas."
                raise GenerationTimeout(
                    f"TapNow Seedream took longer than {minutes} minutes and was still generating." + where +
                    " Running this card again starts a new generation and can spend Tapies again.")
            self.tick("Seedream is still generating", 0.55)
            self.sleep(POLL_SECONDS)

    def patient(self, tool: str, arguments: dict) -> dict:
        """A read of a generation that was already submitted. A short network outage is waited out."""
        deadline = time.monotonic() + NETWORK_PATIENCE
        delay = 2
        while True:
            try:
                return self.client.call(tool, arguments)
            except NetworkError:
                if time.monotonic() + delay > deadline:
                    where = f" ({self.project_url})" if self.project_url else ""
                    raise NetworkError(
                        "Lost the connection to TapNow while Seedream was still generating. "
                        f"The generation keeps going on your TapNow canvas{where}.") from None
                self.tick("Reconnecting to TapNow", 0.5)
                self.sleep(delay)
                delay = min(delay * 2, 20)

    def _done_urls(self, result: dict) -> list[str]:
        urls = []
        for item in _finished_items(result) or []:
            if _state(item) not in DONE_STATES:
                continue
            if item.get("media_type") not in (None, "", "image"):
                continue
            url = _pick(item, ("media_url", "image_url", "url", "download_url"))
            if url:
                urls.append(str(url))
        return urls

    def fetch(self, url: str, name: str) -> Path:
        url = _allowed_url(url, purpose="download")
        out = Path(self.job["out_dir"])
        out.mkdir(parents=True, exist_ok=True)
        dest = out / name
        part = dest.with_suffix(".part")
        try:
            request = Request(url, headers={"User-Agent": tapnow_auth.USER_AGENT})
            with self.opener(request, timeout=120) as response, part.open("wb") as handle:
                while block := response.read(1 << 20):
                    self.job.raise_if_cancelled()
                    handle.write(block)
            suffix = _image_suffix(part)
            dest = dest.with_suffix(suffix)
            part.replace(dest)
        except ValueError:
            raise
        except (URLError, OSError, TimeoutError):
            raise NetworkError("Could not download the image from TapNow. It may still be on your TapNow canvas.") from None
        finally:
            part.unlink(missing_ok=True)
        return dest.resolve()

    def login(self) -> dict:
        tapnow_auth.access_token(self.tick, interactive=True)
        self.tick("Signed in to TapNow", 1.0)
        return {"text": "Signed in to TapNow"}

    def status(self) -> dict:
        if not tapnow_auth.signed_in():
            return {"text": "Sign-in required: run the TapNow Sign In card"}
        client = Client(self.tick, interactive=False)
        try:
            balance = client.call("get_tapies_balance", {})
        except tapnow_auth.SignInRequired:
            return {"text": "Sign-in required: run the TapNow Sign In card"}
        except ToolUnavailable:
            return {"text": "Signed in to TapNow"}
        amount = _balance_amount(balance)
        if amount is None:
            return {"text": "Signed in to TapNow"}
        noun = "Tapie" if amount == 1 else "Tapies"
        return {"text": f"Signed in to TapNow · {amount} {noun}"}


def _balance_amount(result: dict):
    for key in ("spendable", "available", "balance", "tapies"):
        if isinstance(result.get(key), (int, float)) and not isinstance(result.get(key), bool):
            return int(result[key])
    wallet = result.get("wallet")
    if isinstance(wallet, dict):
        for key in ("available", "spendable", "balance"):
            if isinstance(wallet.get(key), (int, float)) and not isinstance(wallet.get(key), bool):
                return int(wallet[key])
    return None


def _pick(payload: dict, keys: tuple[str, ...]):
    for key in keys:
        value = payload.get(key)
        if value not in (None, ""):
            return value
    return None


def _local_file_value(prop: dict, path: Path, content_type: str):
    """The ``local_file`` argument the live schema asks for.

    The TapNow server rejects a bare path. It wants an object ``{"file_name", "file_size"}``, plus a mime field
    when the schema lists one. A string is sent only when the schema's type is string.
    """
    if not isinstance(prop, dict):
        prop = {}
    if prop.get("type") == "string":
        return str(path)
    fields = prop.get("properties") if isinstance(prop.get("properties"), dict) else {}
    if not fields:
        return {"file_name": path.name, "file_size": path.stat().st_size}
    value = {}
    name_key = _first(fields, ("file_name", "filename", "name"))
    size_key = _first(fields, ("file_size", "size_bytes", "size"))
    mime_key = _first(fields, CONTENT_TYPE_KEYS + ("media_type",))
    if name_key:
        value[name_key] = path.name
    if size_key:
        value[size_key] = path.stat().st_size
    if mime_key:
        value[mime_key] = content_type
    if not value:
        names = ", ".join(sorted(fields)) or "none"
        raise RuntimeError(
            "TapNow's local_file object has no file name, size, or type field this extension recognizes "
            f"({names}). Nothing was uploaded.")
    return value


def _secret_key(key: str) -> bool:
    low = str(key).lower()
    return any(part in low for part in _SECRET_KEY_PARTS)


def response_shape(value, depth: int = 0) -> str:
    """Keys and value kinds only. URLs keep their host. Token-like fields are redacted."""
    if depth > 4:
        return "..."
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            if _secret_key(key):
                parts.append(f"{key}=<redacted>")
            else:
                parts.append(f"{key}:{response_shape(item, depth + 1)}")
        return "{" + ", ".join(parts) + "}"
    if isinstance(value, list):
        if not value:
            return "[]"
        return f"[{len(value)}:{response_shape(value[0], depth + 1)}]"
    if isinstance(value, str):
        if value.startswith(("http://", "https://")):
            parts = urlsplit(value)
            return f"url({parts.scheme}://{parts.hostname or ''})"
        return f"str({len(value)})"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if value is None:
        return "null"
    return type(value).__name__


def _header_map(obj: dict) -> dict:
    raw = None
    for key in UPLOAD_HEADER_KEYS:
        if isinstance(obj.get(key), dict):
            raw = obj[key]
            break
    if not raw:
        return {}
    return {str(key): str(item) for key, item in raw.items() if isinstance(key, str)}


def _generic_url_ok(obj: dict) -> bool:
    return any(key in obj for key in ("upload_id", "upload_headers", "headers", "method", "upload_method", "http_method"))


def _http_url(obj: dict, *, generic: bool) -> str | None:
    found = _pick(obj, UPLOAD_URL_KEYS)
    if isinstance(found, str) and found.startswith(("http://", "https://")):
        return found
    if not generic:
        return None
    found = _pick(obj, GENERIC_URL_KEYS)
    if isinstance(found, str) and found.startswith(("http://", "https://")):
        return found
    return None


def _upload_instructions(payload: dict) -> dict:
    """Pull the upload URL, id, method, and headers out of a tool result, including one level of nesting."""
    found = None

    def consider(obj: dict, generic: bool) -> None:
        nonlocal found
        if found is not None:
            return
        url = _http_url(obj, generic=generic)
        if url:
            found = (obj, url)

    if isinstance(payload, dict):
        consider(payload, _generic_url_ok(payload))
        if found is None:
            for key, value in payload.items():
                nested = []
                if isinstance(value, dict):
                    nested = [value]
                elif isinstance(value, list):
                    nested = [item for item in value if isinstance(item, dict)]
                for obj in nested:
                    consider(obj, _generic_url_ok(obj) or "upload" in str(key).lower())
                    if found is not None:
                        break
                if found is not None:
                    break
    if found is None:
        return {"url": None, "upload_id": _pick(payload, UPLOAD_ID_KEYS) if isinstance(payload, dict) else None,
                "method": "PUT", "headers": {}, "content_type": None}
    obj, url = found
    method = _text(obj.get("upload_method") or obj.get("http_method") or obj.get("method")
                   or payload.get("upload_method") or payload.get("method") or "PUT").upper()
    headers = _header_map(obj) or _header_map(payload)
    content_type = _text(obj.get("content_type") or obj.get("mime_type") or payload.get("content_type")
                         or payload.get("mime_type")) or None
    upload_id = _pick(obj, UPLOAD_ID_KEYS) or _pick(payload, UPLOAD_ID_KEYS)
    return {"url": url, "upload_id": None if upload_id is None else str(upload_id), "method": method,
            "headers": headers, "content_type": content_type}


def _items(result: dict) -> list:
    items = result.get("items") or result.get("results")
    if isinstance(items, list) and items:
        return [item for item in items if isinstance(item, dict)]
    if any(result.get(key) for key in ("media_url", "image_url")):
        return [result]
    return []


def _finished_items(result: dict) -> list | None:
    items = _items(result)
    if items:
        if any(_state(item) not in DONE_STATES | FAILED_STATES for item in items):
            return None
        return items
    if _state(result) in DONE_STATES | FAILED_STATES:
        return items
    return None


def handle(kind: str):
    def run(job):
        try:
            return getattr(Jobs(job), kind)()
        except (InsufficientCredits, GenerationTimeout, tapnow_auth.SignInRequired, tapnow_auth.SignInTimedOut,
                tapnow_auth.TransientAuthError, ToolError, ToolUnavailable, NetworkError, ValueError, RuntimeError):
            raise
        except (OSError, KeyError, json.JSONDecodeError) as error:
            raise RuntimeError(f"TapNow {kind} failed ({type(error).__name__})") from None
    return run


if __name__ == "__main__":
    from _worker_host import serve

    serve("TAPNOWCANVAS", {kind: handle(kind) for kind in ("image", "login", "status")})
