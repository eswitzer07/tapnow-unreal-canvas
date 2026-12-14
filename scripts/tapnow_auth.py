"""Sign in to TapNow's hosted MCP server with OAuth 2.1 (authorization code + PKCE, loopback callback).

TapNow publishes a remote MCP server and an OAuth authorization server with dynamic client registration and PKCE
(S256). There is no pre-registered public client for this plugin, so each sign-in registers a public client whose
redirect is the loopback callback it is listening on. Tokens are stored by ``tapnow_store`` and are never written
into the plugin folder.

A bearer in the ``TAPNOW_ACCESS_TOKEN`` environment variable replaces the sign-in (for automation). It is read from
the environment only and never stored. ``python tapnow_auth.py token`` stores a pasted bearer in the same OS store,
for the case where the browser cannot return to the loopback redirect.

Run ``python tapnow_auth.py login|status|logout|token`` from this folder to manage the session by hand. Stdlib only.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import secrets
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

import tapnow_store

VERSION = "0.1.0"
USER_AGENT = f"tapnow-unreal-canvas/{VERSION}"
RESOURCE = os.environ.get("TAPNOW_MCP_URL", "https://mcp.tapnow.ai/api/agent-gateway/mcp/general/mcp")
SCOPE = "mcp.tools.invoke mcp.tools.read"
CALLBACK_PATH = "/callback"
SIGN_IN_TIMEOUT = 600
EXPIRY_MARGIN = 60
PASTE_HINT = ("Paste a TapNow access token instead: in the plugin folder run `python scripts/tapnow_auth.py token` "
              "and paste the token when asked. TapNow does not document a personal access token; use this only if "
              "the browser cannot return to this computer.")


class SignInRequired(RuntimeError):
    """No usable TapNow session, and this call may not open a sign-in."""


class SignInTimedOut(RuntimeError):
    """The browser sign-in was not finished in time. Not an ``OSError``, so the card shows its message."""


class TransientAuthError(RuntimeError):
    """TapNow could not check or refresh the credential just now. Keep the tokens; try again."""


def http(method: str, url: str, *, form: dict | None = None, body: dict | None = None,
         headers: dict | None = None, timeout: float = 30) -> tuple[int, dict, bytes]:
    if urlsplit(url).scheme != "https" and not url.startswith("http://127.0.0.1"):
        raise ValueError("TapNow endpoints must use https")
    data = None
    sent = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    if form is not None:
        data = urlencode(form).encode()
        sent["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        sent["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=sent, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except HTTPError as error:
        return error.code, {k.lower(): v for k, v in (error.headers or {}).items()}, error.read()


def _json(payload: bytes) -> dict:
    try:
        value = json.loads(payload or b"{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _oauth_error(status: int, payload: bytes) -> str:
    return str(_json(payload).get("error") or f"http_{status}")


def discover(resource: str = RESOURCE) -> dict:
    """Read the MCP server's protected-resource metadata, then the authorization server metadata."""
    parts = urlsplit(resource)
    if parts.scheme != "https" or not parts.netloc:
        raise RuntimeError("TapNow's MCP address must be an https URL")
    metadata_url = f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource{parts.path}"
    status, _, payload = http("GET", metadata_url)
    prm = _json(payload)
    if status != 200 or prm.get("resource") != resource or not prm.get("authorization_servers"):
        raise RuntimeError("TapNow's MCP server did not describe its sign-in. " + PASTE_HINT)
    issuer = str(prm["authorization_servers"][0]).rstrip("/")
    status, _, payload = http("GET", issuer + "/.well-known/oauth-authorization-server")
    asm = _json(payload)
    if status != 200 or (asm.get("issuer") or "").rstrip("/") != issuer:
        raise RuntimeError("TapNow's sign-in server did not describe itself. " + PASTE_HINT)
    if "S256" not in asm.get("code_challenge_methods_supported", []):
        raise RuntimeError("TapNow's sign-in server does not offer PKCE. " + PASTE_HINT)
    if not asm.get("registration_endpoint"):
        raise RuntimeError("TapNow's sign-in server does not let this plugin register itself. " + PASTE_HINT)
    keys = ("authorization_endpoint", "token_endpoint", "revocation_endpoint", "registration_endpoint")
    missing = [key for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint") if not asm.get(key)]
    if missing:
        raise RuntimeError("TapNow's sign-in server is missing " + ", ".join(missing) + ". " + PASTE_HINT)
    return {"resource": resource, "issuer": issuer, **{key: asm.get(key) for key in keys}}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class _Callback(BaseHTTPRequestHandler):
    result: dict | None = None
    done: threading.Event

    def do_GET(self):  # noqa: N802 - http.server API
        parts = urlsplit(self.path)
        if parts.path != CALLBACK_PATH:
            self.send_error(404)
            return
        type(self).result = {k: v[0] for k, v in parse_qs(parts.query).items()}
        ok = "code" in type(self).result
        message = ("Signed in to TapNow. You can close this tab and go back to Unreal Canvas." if ok else
                   "TapNow sign-in did not finish. Go back to Unreal Canvas and try again.")
        page = f"<!doctype html><meta charset=utf-8><title>TapNow</title><p>{html.escape(message)}</p>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)
        type(self).done.set()

    def log_message(self, *args):
        pass


def _register(server: dict, redirect_uri: str) -> str:
    status, _, payload = http("POST", server["registration_endpoint"], body={
        "client_name": "TapNow for Unreal Canvas",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "application_type": "native",
        "scope": SCOPE,
    })
    registered = _json(payload)
    if status not in (200, 201) or not registered.get("client_id"):
        error = _oauth_error(status, payload)
        if error == "invalid_redirect_uri":
            raise RuntimeError("TapNow rejected the local sign-in redirect. " + PASTE_HINT)
        raise RuntimeError(f"TapNow did not register this plugin for sign-in ({error}). " + PASTE_HINT)
    return str(registered["client_id"])


def sign_in(tick, *, open_browser=webbrowser.open) -> dict:
    """Run the browser sign-in and store the session. ``tick(message)`` reports what the user should do; it may
    raise to cancel, which closes the callback server."""
    server = discover()
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(24)
    handler = type("Callback", (_Callback,), {"result": None, "done": threading.Event()})
    httpd = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, name="tapnow-callback", daemon=True)
    thread.start()
    try:
        redirect_uri = f"http://127.0.0.1:{httpd.server_port}{CALLBACK_PATH}"
        client_id = _register(server, redirect_uri)
        url = server["authorization_endpoint"] + "?" + urlencode({
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": server["resource"],
            "scope": SCOPE,
            "state": state,
        })
        opened = False
        try:
            opened = bool(open_browser(url))
        except Exception:  # noqa: BLE001 - no browser is not fatal; the URL is shown instead
            opened = False
        tick("Approve TapNow for Unreal Canvas in your browser" if opened else
             f"Open this link to sign in to TapNow: {url}")
        deadline = time.monotonic() + SIGN_IN_TIMEOUT
        last_tick = time.monotonic()
        while not handler.done.wait(1.0):
            if time.monotonic() > deadline:
                raise SignInTimedOut(
                    "Sign-in timed out: approve TapNow for Unreal Canvas in the browser within "
                    f"{SIGN_IN_TIMEOUT // 60} minutes, then run this card again. {PASTE_HINT}")
            if time.monotonic() - last_tick > 15:
                tick("Waiting for you to approve TapNow for Unreal Canvas")
                last_tick = time.monotonic()
    finally:
        httpd.shutdown()
        httpd.server_close()

    result = handler.result or {}
    if result.get("state") != state:
        raise RuntimeError("TapNow sign-in answered for another request")
    if result.get("iss") and result["iss"].rstrip("/") != server["issuer"]:
        raise RuntimeError("TapNow sign-in answered from an unexpected issuer")
    if "error" in result:
        raise RuntimeError(f"TapNow sign-in was not approved ({result['error']}). {PASTE_HINT}")
    if "code" not in result:
        raise RuntimeError("TapNow sign-in returned no code. " + PASTE_HINT)

    tick("Finishing TapNow sign-in")
    status, _, payload = http("POST", server["token_endpoint"], form={
        "grant_type": "authorization_code",
        "code": result["code"],
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": verifier,
        "resource": server["resource"],
    })
    tokens = _json(payload)
    if status != 200 or not tokens.get("access_token"):
        raise RuntimeError(f"TapNow sign-in failed ({_oauth_error(status, payload)}). {PASTE_HINT}")
    client = {"client_id": client_id, "redirect_uri": redirect_uri, "client_name": "TapNow for Unreal Canvas"}
    return _save(server, client, tokens)


def _save(server: dict, client: dict | None, tokens: dict | None, previous: dict | None = None) -> dict:
    session = {
        "resource": server["resource"],
        "issuer": server["issuer"],
        "token_endpoint": server["token_endpoint"],
        "revocation_endpoint": server.get("revocation_endpoint"),
        "authorization_endpoint": server.get("authorization_endpoint"),
        "registration_endpoint": server.get("registration_endpoint"),
    }
    if client:
        session.update(client)
    if tokens:
        session["access_token"] = tokens["access_token"]
        session["expires_at"] = time.time() + float(tokens.get("expires_in") or 900)
        refresh = tokens.get("refresh_token") or (previous or {}).get("refresh_token")
        if refresh:
            session["refresh_token"] = refresh
    tapnow_store.save(session)
    return session


def save_pasted_token(token: str) -> None:
    """Store a bearer the user pasted. It has no refresh token; a later 401 sends them through sign-in again."""
    token = token.strip()
    if not token or any(ch.isspace() for ch in token):
        raise ValueError("Paste a single TapNow access token with no spaces")
    server = {"resource": RESOURCE, "issuer": "", "token_endpoint": "", "revocation_endpoint": None,
              "authorization_endpoint": None, "registration_endpoint": None}
    _save(server, None, {"access_token": token, "expires_in": 60 * 60 * 24 * 7})


def signed_in(session: dict | None = None) -> bool:
    if os.environ.get("TAPNOW_ACCESS_TOKEN", "").strip():
        return True
    session = tapnow_store.load() if session is None else session
    return bool(session.get("refresh_token") or session.get("access_token"))


def _fresh(session: dict, rejected: str | None) -> bool:
    token = session.get("access_token")
    return bool(token) and token != rejected and float(session.get("expires_at", 0)) - EXPIRY_MARGIN > time.time()


def access_token(tick, *, rejected: str | None = None, interactive: bool = True) -> str:
    """A bearer for the MCP server. An environment token is never written to the session store."""
    env = os.environ.get("TAPNOW_ACCESS_TOKEN", "").strip()
    if env:
        if env == rejected:
            raise SignInRequired("TapNow refused TAPNOW_ACCESS_TOKEN. That environment token was not saved. "
                                 "Replace it, or unset it and run the TapNow Sign In card.")
        return env
    session = tapnow_store.load()
    if _fresh(session, rejected):
        return session["access_token"]
    with tapnow_store.locked(tick):
        session = tapnow_store.load()
        if _fresh(session, rejected):
            return session["access_token"]
        if session.get("refresh_token") and session.get("token_endpoint") and session.get("client_id"):
            tick("Refreshing the TapNow sign-in")
            form = {"grant_type": "refresh_token", "refresh_token": session["refresh_token"],
                    "client_id": session["client_id"], "resource": session.get("resource") or RESOURCE}
            try:
                status, _, payload = http("POST", session["token_endpoint"], form=form)
            except (URLError, OSError, TimeoutError):
                raise TransientAuthError("Could not reach TapNow to refresh the sign-in. Try again in a moment.") from None
            tokens = _json(payload)
            if status == 200 and tokens.get("access_token"):
                server = {key: session.get(key) for key in ("resource", "issuer", "token_endpoint", "revocation_endpoint",
                                                           "authorization_endpoint", "registration_endpoint")}
                client = {key: session[key] for key in ("client_id", "redirect_uri", "client_name") if key in session}
                return _save(server, client, tokens, previous=session)["access_token"]
            if status in (429, 503) or status >= 500:
                raise TransientAuthError("TapNow could not refresh the sign-in just now. Try again in a moment.")
            for key_name in ("access_token", "refresh_token", "expires_at"):
                session.pop(key_name, None)
            tapnow_store.save(session)
        if not interactive:
            raise SignInRequired("Sign in to TapNow first: run the TapNow Sign In card.")
        return sign_in(tick)["access_token"]


def sign_out() -> bool:
    """Revoke the authorization (best effort) and forget the tokens. An environment token is left untouched."""
    with tapnow_store.locked():
        session = tapnow_store.load()
        token = session.get("refresh_token") or session.get("access_token")
        if token and session.get("revocation_endpoint") and session.get("client_id"):
            try:
                http("POST", session["revocation_endpoint"], form={"token": token, "client_id": session["client_id"]})
            except (URLError, OSError, TimeoutError):
                pass
        had = bool(token)
        for key_name in ("access_token", "refresh_token", "expires_at"):
            session.pop(key_name, None)
        if session:
            tapnow_store.save(session)
        return had


def _cli(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "status"
    if command == "login":
        access_token(print, interactive=True)
        print("Signed in to TapNow")
    elif command == "logout":
        print("Signed out of TapNow" if sign_out() else "No TapNow session was saved")
    elif command == "status":
        print("Session saved" if signed_in() else "Sign-in required")
    elif command == "token":
        print("Paste a TapNow access token and press Enter.", file=sys.stderr)
        save_pasted_token(sys.stdin.readline())
        print("Saved the TapNow access token for this operating-system account")
    else:
        print("usage: tapnow_auth.py login|status|logout|token", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
