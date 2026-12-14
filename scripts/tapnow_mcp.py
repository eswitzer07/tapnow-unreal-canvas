"""A minimal client for TapNow's hosted MCP server (Streamable HTTP, one JSON response or an SSE body per POST).

The server requires a bearer from ``tapnow_auth``. Stdlib only.

Run ``python tapnow_mcp.py tools`` from this folder to print the server's tools and their input schemas, or
``python tapnow_mcp.py call <tool> '<json arguments>'`` to call one (``create_image`` spends Tapies).
"""
from __future__ import annotations

import itertools
import json
import sys
import time
from urllib.error import URLError

import tapnow_auth

PROTOCOL_VERSION = "2025-11-25"
MAX_RETRIES = 3
INVALID_PARAMS = -32602
_ids = itertools.count(1)


class ToolError(RuntimeError):
    """The server refused a tool call; the message is the server's reason."""


class InsufficientCredits(ToolError):
    """The account cannot pay for this generation. Nothing further should be submitted."""


class ToolUnavailable(RuntimeError):
    """The server does not offer this tool to this sign-in right now."""


class RpcError(RuntimeError):
    """The server refused an MCP request; ``code`` is its JSON-RPC error code."""

    def __init__(self, message: str, code=None):
        super().__init__(message)
        self.code = code


class NetworkError(RuntimeError):
    """TapNow could not be reached (after a few quick retries). The call may be tried again."""


_CREDIT_PHRASES = (
    "not enough tapies",
    "insufficient tapies",
    "out of tapies",
    "not enough credits",
    "insufficient credits",
    "insufficient balance",
    "payment required",
    "quota exceeded",
)


def classify_tool_failure(name: str, message: str) -> None:
    """Raise the error type the card should show. ``message`` is the server's own text."""
    text = (message or "").strip()
    low = text.lower()
    detail = f" TapNow said: {text}" if text else ""
    if any(phrase in low for phrase in _CREDIT_PHRASES):
        raise InsufficientCredits(
            "TapNow refused this generation because the account does not have enough Tapies. "
            "Check Manage Tapies & plans in TapNow, then run the card again." + detail)
    if "seedream-5-pro" in low and any(phrase in low for phrase in ("free account", "free plan", "lite only",
                                                                   "paid plan", "upgrade")):
        raise InsufficientCredits(
            "Seedream 5.0 Pro is not available on this TapNow plan. Free accounts can use Seedream 5.0 Lite only. "
            "Choose Seedream 5.0 Lite, or add Tapies, then run the card again." + detail)
    raise ToolError(f"{name}: " + (text or "refused by TapNow"))


class Client:
    def __init__(self, tick=lambda message: None, *, interactive: bool = True, resource: str | None = None,
                 token: str | None = None):
        self.tick = tick
        self.interactive = interactive
        self.resource = resource or tapnow_auth.RESOURCE
        self.protocol = PROTOCOL_VERSION
        self._token = token
        self._initialized = False

    def _post(self, message: dict, *, expect_reply: bool = True, timeout: float = 120) -> dict | None:
        if self._token is None:
            self._token = tapnow_auth.access_token(self.tick, interactive=self.interactive)
        refreshed = False
        for attempt in range(MAX_RETRIES + 1):
            headers = {
                "Authorization": "Bearer " + self._token,
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": self.protocol,
            }
            try:
                status, response_headers, payload = tapnow_auth.http(
                    "POST", self.resource, body=message, headers=headers, timeout=timeout)
            except (URLError, OSError, TimeoutError):
                if attempt == MAX_RETRIES:
                    raise NetworkError("Could not reach TapNow. Check the network and try again.") from None
                time.sleep(min(2 ** attempt, 8))
                continue
            www = response_headers.get("www-authenticate", "")
            if status == 401 and not refreshed and "invalid_token" in www:
                refreshed = True
                self._token = tapnow_auth.access_token(self.tick, rejected=self._token, interactive=self.interactive)
                continue
            if status == 401:
                self._token = None
                raise tapnow_auth.SignInRequired(
                    "TapNow refused the sign-in. Run the TapNow Sign In card and approve TapNow for Unreal Canvas "
                    "in the browser.")
            if status == 402:
                raise InsufficientCredits(
                    "TapNow refused this generation because the account does not have enough Tapies (HTTP 402). "
                    "Check Manage Tapies & plans in TapNow, then run the card again.")
            if status == 403:
                raise tapnow_auth.SignInRequired(
                    "TapNow refused this request (HTTP 403). Run the TapNow Sign In card and approve access again.")
            if status in (429, 503) and attempt < MAX_RETRIES:
                delay = response_headers.get("retry-after", "")
                time.sleep(min(float(delay), 30.0) if delay.replace(".", "", 1).isdigit() else min(2 ** attempt, 8))
                continue
            if status == 202 and not expect_reply:
                return None
            if status != 200:
                raise RuntimeError(f"TapNow MCP answered HTTP {status}. Try again in a moment.")
            return _reply(response_headers.get("content-type", ""), payload, message.get("id"))
        raise RuntimeError("TapNow MCP kept refusing the request. Try again later.")

    def _rpc(self, method: str, params: dict | None = None, *, timeout: float = 120) -> dict:
        request_id = next(_ids)
        reply = self._post({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}},
                           timeout=timeout)
        if reply is None:
            raise RuntimeError(f"TapNow MCP gave no answer to {method}")
        if "error" in reply:
            error = reply["error"] or {}
            raise RpcError(f"TapNow MCP refused {method}: {error.get('message') or error.get('code')}", error.get("code"))
        return reply.get("result") or {}

    def initialize(self) -> dict:
        result = self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "tapnow-unreal-canvas", "version": tapnow_auth.VERSION},
        })
        self.protocol = result.get("protocolVersion") or PROTOCOL_VERSION
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_reply=False)
        self._initialized = True
        return result

    def list_tools(self) -> list[dict]:
        if not self._initialized:
            self.initialize()
        tools, cursor = [], None
        while True:
            result = self._rpc("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(result.get("tools") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                return tools

    def call(self, name: str, arguments: dict, *, timeout: float = 120) -> dict:
        if not self._initialized:
            self.initialize()
        try:
            result = self._rpc("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        except RpcError as error:
            if error.code == INVALID_PARAMS and "unknown tool" in str(error).lower():
                raise ToolUnavailable(
                    f"TapNow is not offering {name} to this sign-in. Try again later; if it keeps happening, "
                    "update TapNow for Unreal Canvas.") from None
            raise
        texts = [block.get("text", "") for block in result.get("content") or [] if isinstance(block, dict)
                 and block.get("type") == "text"]
        if result.get("isError"):
            classify_tool_failure(name, " ".join(texts).strip())
        if isinstance(result.get("structuredContent"), dict):
            structured = result["structuredContent"]
            if isinstance(structured.get("error"), str) and structured["error"].strip():
                classify_tool_failure(name, structured["error"])
            return structured
        for text in texts:
            try:
                value = json.loads(text)
            except ValueError:
                continue
            if isinstance(value, dict):
                if isinstance(value.get("error"), str) and value["error"].strip():
                    classify_tool_failure(name, value["error"])
                return value
        return {"text": "\n".join(texts)}


def _reply(content_type: str, payload: bytes, request_id) -> dict | None:
    if "text/event-stream" in content_type:
        for line in payload.decode("utf-8", "replace").splitlines():
            if not line.startswith("data:"):
                continue
            try:
                message = json.loads(line[5:].strip())
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == request_id:
                return message
        return None
    try:
        message = json.loads(payload or b"null")
    except ValueError:
        raise RuntimeError("TapNow MCP answered with something other than JSON") from None
    if isinstance(message, list):
        message = next((item for item in message if isinstance(item, dict) and item.get("id") == request_id), None)
    return message if isinstance(message, dict) else None


def _cli(argv: list[str]) -> int:
    client = Client(print)
    if len(argv) > 1 and argv[1] == "tools":
        print(json.dumps(client.list_tools(), indent=2, ensure_ascii=False))
        return 0
    if len(argv) > 2 and argv[1] == "call":
        arguments = json.loads(argv[3]) if len(argv) > 3 else {}
        print(json.dumps(client.call(argv[2], arguments), indent=2, ensure_ascii=False))
        return 0
    print("usage: tapnow_mcp.py tools | call <tool> '<json>'", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
