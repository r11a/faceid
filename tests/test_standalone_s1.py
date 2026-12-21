"""Standalone S1: Access1 login boundary, edition switches, HA path unchanged."""
import asyncio
import http.server
import json
import os
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app import access1_admin, access1_setup, standalone_auth
from app.standalone_auth import Access1Boundary, SessionVerifier, Unavailable

TOKEN = "a" * 64
OTHER = "b" * 64
ORIGIN = "https://door.example"
FACEID = "https://door.example:8600"
SESSION = "__Host-access1=" + TOKEN


def inner_app():
    app = FastAPI()

    @app.api_route("/api/{name}", methods=["GET", "POST"])
    async def echo(name: str, request: Request):
        return {"user": request.headers.get("x-remote-user-name"),
                "id": request.headers.get("x-remote-user-id"),
                "state": (request.scope.get("state") or {}).get("access1_user")}

    @app.get("/")
    async def index():
        return {"page": True}
    return app


def client(users, calls=None):
    def fetch(token):
        if calls is not None:
            calls.append(token)
        value = users.get(token)
        if isinstance(value, Exception):
            raise value
        return value
    verifier = SessionVerifier(ORIGIN, "unused", fetch=fetch)
    boundary = Access1Boundary(inner_app(), verifier, faceid_origin=FACEID,
                               login_url=ORIGIN + "/standalone/login")
    return TestClient(boundary, base_url=FACEID)


ADMIN = {"username": "admin", "role": "system_admin"}
GUARD = {"username": "gate", "role": "guard"}


class BoundaryTest(unittest.TestCase):
    def test_health_is_open(self):
        response = client({}).get("/api/health")
        self.assertEqual(response.status_code, 200)

    def test_page_without_session_goes_to_access1_login(self):
        response = client({}).get("/", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], ORIGIN + "/standalone/login")

    def test_api_without_session_is_refused(self):
        self.assertEqual(client({}).get("/api/people").status_code, 401)

    def test_restricted_access1_role_is_refused(self):
        response = client({TOKEN: GUARD}).get("/api/people", headers={"Cookie": SESSION})
        self.assertEqual(response.status_code, 403)

    def test_administrator_passes_with_verified_identity_only(self):
        response = client({TOKEN: ADMIN}).get(
            "/api/people", headers={"Cookie": SESSION, "X-Remote-User-Id": "f" * 32, "X-Remote-User-Name": "intruder",
                     "X-Ingress-Path": "/api/hassio_ingress/x"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"user": "admin", "id": "access1:admin", "state": ADMIN})

    def test_changes_need_faceid_origin(self):
        api = client({TOKEN: ADMIN})
        self.assertEqual(api.post("/api/x", headers={"Cookie": SESSION}).status_code, 403)
        self.assertEqual(api.post("/api/x", headers={"Cookie": SESSION,
                                                     "Origin": "https://door.example:8971"}).status_code, 403)
        self.assertEqual(api.post("/api/x", headers={"Cookie": SESSION, "Origin": FACEID}).status_code, 200)

    def test_access1_unavailable_fails_closed(self):
        response = client({TOKEN: Unavailable("access1_unreachable")}).get(
            "/api/people", headers={"Cookie": SESSION})
        self.assertEqual(response.status_code, 503)

    def test_malformed_token_never_reaches_access1(self):
        calls = []
        response = client({}, calls).get("/api/people", headers={"Cookie": "__Host-access1=short"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(calls, [])

    def test_session_check_is_reused_briefly(self):
        calls = []
        api = client({TOKEN: ADMIN}, calls)
        for _ in range(3):
            api.get("/api/people", headers={"Cookie": SESSION})
        self.assertEqual(calls, [TOKEN])

    def test_refused_session_is_not_cached(self):
        users, calls = {}, []
        api = client(users, calls)
        api.get("/api/people", headers={"Cookie": "__Host-access1=" + OTHER})
        users[OTHER] = ADMIN
        self.assertEqual(api.get("/api/people", headers={"Cookie": "__Host-access1=" + OTHER}).status_code, 200)
        self.assertEqual(calls, [OTHER, OTHER])


def request(method="POST", headers=None, user=None, host="127.0.0.1"):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "method": method, "path": "/api/setup/apply", "headers": raw,
             "client": (host, 1234), "query_string": b""}
    if user:
        scope["state"] = {"access1_user": user}
    return Request(scope)


JSON = {"content-type": "application/json", "x-faceid-setup": "1"}


class EditionSwitchTest(unittest.TestCase):
    def run_admin(self, req):
        return asyncio.run(access1_admin.require_setup_admin(req))

    def test_home_assistant_edition_unchanged(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FACEID_EDITION", None)
            with self.assertRaises(HTTPException) as caught:
                self.run_admin(request(headers=JSON, user=ADMIN))
            self.assertEqual(caught.exception.detail, "Open FaceID through the Home Assistant sidebar")
            self.assertEqual(access1_setup.addon_hostname(), "")

    def test_standalone_setup_admin(self):
        with mock.patch.dict(os.environ, {"FACEID_EDITION": "standalone"}):
            self.assertEqual(self.run_admin(request(headers=JSON, user=ADMIN)), "access1:admin")
            for req in (request(headers=JSON, user=GUARD), request(headers=JSON),
                        request(headers={"content-type": "application/json"}, user=ADMIN),
                        request(headers={"x-faceid-setup": "1"}, user=ADMIN)):
                with self.assertRaises(HTTPException) as caught:
                    self.run_admin(req)
                self.assertEqual(caught.exception.status_code, 403)
            self.assertEqual(self.run_admin(request("GET", user=ADMIN)), "access1:admin")

    def test_standalone_hostname(self):
        with mock.patch.dict(os.environ, {"FACEID_EDITION": "standalone"}):
            os.environ.pop("FACEID_HOSTNAME", None)
            self.assertEqual(access1_setup.addon_hostname(), "local-faceid")
            os.environ["FACEID_HOSTNAME"] = "bad host/"
            self.assertEqual(access1_setup.addon_hostname(), "")


class OriginTest(unittest.TestCase):
    def check(self, value):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "standalone.json"
            path.write_text(json.dumps({"origin": value}))
            return standalone_auth.access1_origin(path)

    def test_origin_rules_match_access1(self):
        self.assertEqual(self.check("https://door.example"), "https://door.example")
        self.assertEqual(self.check("https://192.168.1.20"), "https://192.168.1.20")
        for bad in ("http://door.example", "https://door.example/x", "https://door.example:8443",
                    "https://Door.example", ""):
            with self.assertRaises(ValueError):
                self.check(bad)


def certificate(folder):
    cert_path, key_path = str(Path(folder) / "cert.pem"), str(Path(folder) / "key.pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=door.example", "-addext", "subjectAltName=DNS:door.example",
                    "-keyout", key_path, "-out", cert_path],
                   check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return cert_path, key_path


class AccessOneSessionEndpointTest(unittest.TestCase):
    """The real HTTPS check: TCP to 127.0.0.1, TLS verified for the Access1 host name."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.cert, key = certificate(self.folder.name)
        seen = self.seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Host"), self.headers.get("Cookie")))
                if self.headers.get("Cookie") == "__Host-access1=" + TOKEN:
                    body, status = json.dumps({"username": "admin", "role": "system_admin",
                                               "csrf": "x"}).encode(), 200
                else:
                    body, status = b'{"detail":"sign in required"}', 401
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.folder.cleanup()

    def verifier(self, origin=ORIGIN):
        return SessionVerifier(origin, self.cert, port=self.server.server_address[1])

    def test_session_lookup(self):
        self.assertEqual(self.verifier().check(TOKEN), ADMIN)
        self.assertIsNone(self.verifier().check(OTHER))
        self.assertEqual(self.seen[0], ("/standalone/session", "door.example", "__Host-access1=" + TOKEN))

    def test_wrong_certificate_name_is_unavailable(self):
        with self.assertRaises(Unavailable):
            self.verifier("https://other.example").check(TOKEN)
        self.assertEqual(self.seen, [])


if __name__ == "__main__":
    unittest.main()
