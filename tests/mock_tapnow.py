"""A local Streamable-HTTP stand-in for TapNow's MCP server.

It speaks the JSON-RPC messages the real client sends and checks each tool call against
tests/fixtures/hosted-tools.json. Nothing here talks to TapNow.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FIXTURE = json.loads((Path(__file__).resolve().parent / "fixtures" / "hosted-tools.json").read_text(encoding="utf-8"))
TOOLS = FIXTURE["tools"]
BY_NAME = {tool["name"]: tool for tool in TOOLS}
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _value_problem(label: str, prop: dict, value):
    kind = prop.get("type")
    if kind == "string" and not isinstance(value, str):
        return f"{label} must be a string"
    if kind == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
        return f"{label} must be an integer"
    if kind == "array" and not isinstance(value, list):
        return f"{label} must be an array"
    if kind == "object":
        if not isinstance(value, dict):
            return f"{label} must be an object"
        fields = prop.get("properties") or {}
        for required in prop.get("required") or []:
            if required not in value:
                return f"missing {label}.{required}"
        for key, item in value.items():
            if fields and key not in fields:
                return f"unexpected argument {label}.{key}"
            if key in fields:
                problem = _value_problem(f"{label}.{key}", fields[key], item)
                if problem:
                    return problem
        return None
    enum = prop.get("enum")
    if enum and value not in enum:
        return f"{label} must be one of {enum}"
    return None


def schema_problem(name: str, arguments: dict) -> str | None:
    tool = BY_NAME.get(name)
    if tool is None:
        return None
    schema = tool["inputSchema"]
    properties = schema.get("properties") or {}
    for key in schema.get("required") or []:
        if key not in arguments:
            return f"missing {key}"
    for key, value in arguments.items():
        if key not in properties:
            return f"unexpected argument {key}"
        problem = _value_problem(key, properties[key], value)
        if problem:
            return problem
    return None


class State:
    def __init__(self):
        self.calls = []
        self.headers = []
        self.uploads = []
        self.sse = False
        self.unavailable = 0
        self.reject_all = False
        self.token = "good-token"
        self.balance = 40
        self.generating_polls = 1
        self.polls = 0
        self.create_error = None
        self.port = 0


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        if self.path.split("?", 1)[0] != "/media/result.png":
            self.send_error(404)
            return
        self._bytes(200, PNG, "image/png")

    def do_PUT(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        self.server.state.uploads.append(self.rfile.read(length))
        self._bytes(200, b"", "text/plain")

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        message = json.loads(self.rfile.read(length) or b"{}")
        state = self.server.state
        state.headers.append({key.lower(): value for key, value in self.headers.items()})
        if not self.path.startswith("/mcp"):
            self.send_error(404)
            return
        if state.reject_all or self.headers.get("Authorization", "") != "Bearer " + state.token:
            body = b'{"error":"invalid_token"}'
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Bearer error="invalid_token"')
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if message.get("method") == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if state.unavailable and message.get("id") is not None:
            state.unavailable -= 1
            body = b'{"error":"unavailable"}'
            self.send_response(503)
            self.send_header("Retry-After", "0")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        reply = self._reply(message)
        encoded = json.dumps(reply).encode()
        if state.sse:
            encoded = b"event: message\ndata: " + encoded + b"\n\n"
            self._bytes(200, encoded, "text/event-stream")
            return
        self._bytes(200, encoded, "application/json")

    def _reply(self, message: dict) -> dict:
        method = message.get("method")
        params = message.get("params") or {}
        state = self.server.state
        if method == "tools/call" and params.get("name") not in BY_NAME:
            state.calls.append((params.get("name"), params.get("arguments") or {}))
            return {"jsonrpc": "2.0", "id": message.get("id"), "error": {
                "code": -32602, "message": f"unknown tool: {params.get('name')}"}}
        if method == "tools/call" and state.create_error and params.get("name") == "create_image":
            arguments = params.get("arguments") or {}
            state.calls.append(("create_image", arguments))
            text = schema_problem("create_image", arguments) or state.create_error
            result = {"content": [{"type": "text", "text": text}], "isError": True}
        else:
            result = self._result(method, params)
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}

    def _result(self, method: str, params: dict) -> dict:
        state = self.server.state
        if method == "initialize":
            state.calls.append(("initialize", params))
            return {"protocolVersion": params.get("protocolVersion") or "2025-11-25", "capabilities": {}}
        if method == "tools/list":
            state.calls.append(("tools/list", params))
            return {"tools": TOOLS}
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            state.calls.append((name, arguments))
            problem = schema_problem(name, arguments)
            if problem:
                return {"content": [{"type": "text", "text": problem}], "isError": True}
            return {"content": [{"type": "text", "text": ""}], "structuredContent": self._tool(name, arguments)}
        state.calls.append((method, params))
        return {}

    def _tool(self, name: str, arguments: dict) -> dict:
        state = self.server.state
        if name == "get_tapies_balance":
            return {"spendable": state.balance, "wallet": {"available": state.balance}}
        if name == "estimate_generation_cost":
            return {"covered": True, "tapies": 4, "balance": state.balance}
        if name == "upload_image":
            if arguments.get("upload_id"):
                return {"image_id": "img-" + arguments["upload_id"], "project_id": "proj-1"}
            local = arguments.get("local_file")
            mime = "image/png"
            if isinstance(local, dict):
                mime = local.get("mime_type") or local.get("content_type") or mime
            elif isinstance(arguments.get("content_type"), str):
                mime = arguments["content_type"]
            upload_id = f"up-{len(state.uploads) + 1}"
            return {
                "upload_id": upload_id,
                "upload_url": f"http://127.0.0.1:{state.port}/upload",
                "upload_method": "PUT",
                "upload_headers": {"Content-Type": mime},
            }
        if name == "create_image":
            return {
                "node_ids": ["node-1"],
                "project_id": "proj-1",
                "project_url": "https://app.tapnow.ai/canvas/proj-1",
                "applied_params": {"model": arguments.get("model"), "resolution": arguments.get("resolution")},
            }
        if name == "get_production_result":
            state.polls += 1
            if state.polls <= state.generating_polls:
                return {"status": "generating", "project_id": arguments.get("project_id"),
                        "items": [{"node_id": "node-1", "status": "generating"}]}
            return {
                "status": "done",
                "project_id": arguments.get("project_id"),
                "items": [{
                    "node_id": "node-1",
                    "status": "done",
                    "media_type": "image",
                    "media_url": f"http://127.0.0.1:{state.port}/media/result.png",
                }],
            }
        return {}

    def _bytes(self, status: int, payload: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class Server:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.state = State()
        self.state.port = self.httpd.server_port
        self.httpd.state = self.state
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/mcp"
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="tapnow-mock", daemon=True)

    def start(self) -> "Server":
        self.thread.start()
        return self

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
