"""OAuth client tests against a fake TapNow authorization server. Discovery URLs match the live metadata."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import tapnow_auth  # noqa: E402
import tapnow_store  # noqa: E402

RESOURCE = "https://mcp.tapnow.ai/api/agent-gateway/mcp/general/mcp"
ISSUER = "https://oauth.tapnow.ai"
PRM = {
    "resource": RESOURCE,
    "authorization_servers": [ISSUER],
    "scopes_supported": ["mcp.tools.invoke", "mcp.tools.read"],
    "bearer_methods_supported": ["header"],
}
ASM = {
    "issuer": ISSUER,
    "authorization_endpoint": ISSUER + "/authorize",
    "token_endpoint": ISSUER + "/token",
    "revocation_endpoint": ISSUER + "/revoke",
    "registration_endpoint": ISSUER + "/oauth/register",
    "code_challenge_methods_supported": ["S256"],
    "grant_types_supported": ["authorization_code", "refresh_token"],
    "token_endpoint_auth_methods_supported": ["none", "client_secret_basic"],
}


class MemoryStore:
    def __init__(self):
        self.session = {}
        self.saved = []

    def load(self):
        return dict(self.session)

    def save(self, session):
        self.saved.append(json.loads(json.dumps(session)))
        self.session = dict(session)


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patchers = [
            mock.patch.object(tapnow_store, "load", self.store.load),
            mock.patch.object(tapnow_store, "save", self.store.save),
            mock.patch.object(tapnow_store, "state_dir", return_value=Path(self.tmp.name)),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_discover_reads_the_protected_resource_then_the_authorization_server(self):
        seen = []

        def fake_http(method, url, **kwargs):
            seen.append((method, url))
            if url.endswith("/.well-known/oauth-protected-resource/api/agent-gateway/mcp/general/mcp"):
                return 200, {}, json.dumps(PRM).encode()
            if url == ISSUER + "/.well-known/oauth-authorization-server":
                return 200, {}, json.dumps(ASM).encode()
            raise AssertionError(url)

        with mock.patch.object(tapnow_auth, "http", fake_http):
            server = tapnow_auth.discover(RESOURCE)
        self.assertEqual(server["registration_endpoint"], ISSUER + "/oauth/register")
        self.assertEqual(server["resource"], RESOURCE)
        self.assertEqual(seen[0][1], "https://mcp.tapnow.ai/.well-known/oauth-protected-resource/api/agent-gateway/mcp/general/mcp")

    def test_sign_in_registers_a_loopback_client_and_stores_tokens(self):
        recorded = {}

        def fake_http(method, url, **kwargs):
            if "oauth-protected-resource" in url:
                return 200, {}, json.dumps(PRM).encode()
            if url.endswith("/.well-known/oauth-authorization-server"):
                return 200, {}, json.dumps(ASM).encode()
            if url.endswith("/oauth/register"):
                recorded["register"] = kwargs["body"]
                return 201, {}, json.dumps({"client_id": "DC-test", "token_endpoint_auth_method": "none"}).encode()
            if url.endswith("/token"):
                recorded["token"] = kwargs["form"]
                return 200, {}, json.dumps({
                    "access_token": "atk", "refresh_token": "rtk", "expires_in": 3600, "token_type": "Bearer",
                }).encode()
            raise AssertionError(url)

        def open_browser(url):
            query = parse_qs(urlsplit(url).query)
            recorded["authorize"] = query
            callback = query["redirect_uri"][0] + "?" + urlencode({
                "code": "auth-code", "state": query["state"][0], "iss": ISSUER,
            })
            with urlopen(callback, timeout=5) as response:
                self.assertEqual(response.status, 200)
            return True

        with mock.patch.object(tapnow_auth, "http", fake_http):
            session = tapnow_auth.sign_in(lambda _message: None, open_browser=open_browser)
        self.assertEqual(session["access_token"], "atk")
        self.assertEqual(session["refresh_token"], "rtk")
        self.assertEqual(recorded["register"]["token_endpoint_auth_method"], "none")
        self.assertNotIn("client_secret", recorded["register"])
        redirect = recorded["register"]["redirect_uris"][0]
        self.assertRegex(redirect, r"^http://127\.0\.0\.1:\d+/callback$")
        self.assertEqual(recorded["authorize"]["redirect_uri"], [redirect])
        self.assertEqual(recorded["authorize"]["resource"], [RESOURCE])
        self.assertEqual(recorded["authorize"]["code_challenge_method"], ["S256"])
        self.assertEqual(recorded["token"]["grant_type"], "authorization_code")
        self.assertEqual(recorded["token"]["code"], "auth-code")
        self.assertEqual(recorded["token"]["redirect_uri"], redirect)
        self.assertEqual(recorded["token"]["client_id"], "DC-test")
        self.assertTrue(recorded["token"]["code_verifier"])
        self.assertNotIn("client_secret", recorded["token"])
        self.assertEqual(self.store.session["access_token"], "atk")

    def test_environment_token_is_used_and_not_stored(self):
        with mock.patch.dict("os.environ", {"TAPNOW_ACCESS_TOKEN": "env-token"}):
            self.assertEqual(tapnow_auth.access_token(lambda _m: None, interactive=False), "env-token")
            self.assertEqual(self.store.saved, [])
            with self.assertRaises(tapnow_auth.SignInRequired) as caught:
                tapnow_auth.access_token(lambda _m: None, rejected="env-token", interactive=True)
        self.assertIn("TAPNOW_ACCESS_TOKEN", str(caught.exception))
        self.assertEqual(self.store.saved, [])

    def test_refresh_rotates_the_stored_token(self):
        self.store.session = {
            "resource": RESOURCE, "issuer": ISSUER, "client_id": "DC-test",
            "token_endpoint": ISSUER + "/token", "access_token": "old", "refresh_token": "rtk",
            "expires_at": 0,
        }

        def fake_http(method, url, **kwargs):
            self.assertEqual(kwargs["form"]["grant_type"], "refresh_token")
            self.assertEqual(kwargs["form"]["refresh_token"], "rtk")
            self.assertEqual(kwargs["form"]["resource"], RESOURCE)
            return 200, {}, json.dumps({"access_token": "new", "refresh_token": "rtk-2", "expires_in": 900}).encode()

        with mock.patch.object(tapnow_auth, "http", fake_http):
            self.assertEqual(tapnow_auth.access_token(lambda _m: None, interactive=False), "new")
        self.assertEqual(self.store.session["refresh_token"], "rtk-2")
        self.assertEqual(self.store.session["access_token"], "new")

    def test_sign_in_timeout_names_the_card(self):
        def fake_http(method, url, **kwargs):
            if "oauth-protected-resource" in url:
                return 200, {}, json.dumps(PRM).encode()
            if url.endswith("/.well-known/oauth-authorization-server"):
                return 200, {}, json.dumps(ASM).encode()
            if url.endswith("/oauth/register"):
                return 201, {}, json.dumps({"client_id": "DC-test"}).encode()
            raise AssertionError(url)

        with mock.patch.object(tapnow_auth, "http", fake_http), \
                mock.patch.object(tapnow_auth, "SIGN_IN_TIMEOUT", 0):
            with self.assertRaises(tapnow_auth.SignInTimedOut) as caught:
                tapnow_auth.sign_in(lambda _m: None, open_browser=lambda _url: True)
        self.assertIn("timed out", str(caught.exception).lower())
        self.assertIn("run this card again", str(caught.exception))

    def test_a_rejected_loopback_redirect_points_at_the_paste_fallback(self):
        def fake_http(method, url, **kwargs):
            if "oauth-protected-resource" in url:
                return 200, {}, json.dumps(PRM).encode()
            if url.endswith("/.well-known/oauth-authorization-server"):
                return 200, {}, json.dumps(ASM).encode()
            if url.endswith("/oauth/register"):
                return 400, {}, json.dumps({"error": "invalid_redirect_uri"}).encode()
            raise AssertionError(url)

        with mock.patch.object(tapnow_auth, "http", fake_http):
            with self.assertRaisesRegex(RuntimeError, "tapnow_auth.py token"):
                tapnow_auth.sign_in(lambda _m: None, open_browser=lambda _url: True)

    def test_pasted_token_is_stored_without_a_refresh_token(self):
        tapnow_auth.save_pasted_token("pasted-token")
        self.assertEqual(self.store.session["access_token"], "pasted-token")
        self.assertNotIn("refresh_token", self.store.session)
        with self.assertRaises(ValueError):
            tapnow_auth.save_pasted_token("two tokens")


if __name__ == "__main__":
    unittest.main()
