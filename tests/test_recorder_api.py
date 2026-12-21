import io
import json
import os
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import recorder_api
from app.standalone_auth import Access1Boundary, SessionVerifier


class RecorderApiTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"FACEID_EDITION": "standalone"}))
        app = FastAPI()
        recorder_api.register(app)
        origin = "https://site.test"
        self.user = {"username": "admin", "role": "system_admin"}
        auth = SessionVerifier(origin, "", fetch=lambda token: self.user)
        self.client = TestClient(Access1Boundary(app, auth, faceid_origin=origin, login_url=origin),
                                 base_url=origin)
        self.headers = {"Cookie": "__Host-access1=" + "a" * 64, "Origin": origin, "X-FaceID-Setup": "1"}
        socket_module = self.enterContext(patch("app.recorder_api.socket"))
        self.socket = socket_module.socket.return_value.__enter__.return_value

    def reply(self, data):
        self.socket.makefile.return_value.__enter__.return_value = io.BytesIO(data)

    def test_status_and_all_allowed_actions_use_fixed_socket_verbs(self):
        for action in ("status", "start", "stop", "external", "frigate"):
            state = {"mode": "frigate", "running": action != "stop"}
            self.reply(json.dumps(state).encode() + b"\n")
            if action == "status":
                response = self.client.get("/api/recorder", headers=self.headers)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
            else:
                response = self.client.post("/api/recorder", json={"action": action}, headers=self.headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), state)
            self.socket.connect.assert_called_with("/run/faceid-recorder/control.sock")
            self.socket.sendall.assert_called_with(action.encode() + b"\n")

    def test_rejects_arbitrary_actions_and_arguments(self):
        for body in ({"action": "start\nstop"}, {"action": "start", "target": "faceid"}):
            response = self.client.post("/api/recorder", json=body, headers=self.headers)
            self.assertEqual(response.status_code, 422)
        self.socket.connect.assert_not_called()

    def test_remove_original_requires_explicit_playback_confirmation(self):
        for body in ({"action": "remove_original"}, {"action": "remove_original", "playback_verified": False},
                     {"action": "remove_original", "playback_verified": 1},
                     {"action": "remove_original", "playback_verified": True, "path": "/tmp"}):
            response = self.client.post("/api/recorder", json=body, headers=self.headers)
            self.assertEqual(response.status_code, 422)
        self.socket.connect.assert_not_called()
        self.reply(b'{"mode":"frigate","running":true,"busy":true}\n')
        payload = {"action": "remove_original", "playback_verified": True}
        self.assertEqual(self.client.post("/api/recorder", json=payload, headers=self.headers).status_code, 200)
        self.socket.sendall.assert_called_once_with(b"remove_original\n")

    def test_capacity_uses_integer_decimal_gb(self):
        for size in (1, 30, 100000):
            self.reply(b'{"mode":"frigate","running":false,"cap_gb":null,"busy":true}\n')
            response = self.client.post("/api/recorder", json={"action": "cap", "cap_gb": size},
                                        headers=self.headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["busy"])
            self.socket.sendall.assert_called_with(f"cap {size}\n".encode())

    def test_capacity_rejects_invalid_type_range_and_other_verbs(self):
        invalid = [{"action": "cap"}, {"action": "start", "cap_gb": 3}, {"action": "cap", "cap_gb": 3, "path": "/"}]
        for size in (None, 0, -1, 3.5, "5", True, 100001):
            invalid.append({"action": "cap", "cap_gb": size})
        for body in invalid:
            response = self.client.post("/api/recorder", json=body, headers=self.headers)
            self.assertEqual(response.status_code, 422, body)
        self.socket.connect.assert_not_called()

    def test_requires_session_and_admin(self):
        self.assertEqual(self.client.get("/api/recorder").status_code, 401)
        self.user["role"] = "guard"
        self.assertEqual(self.client.get("/api/recorder", headers=self.headers).status_code, 403)
        self.socket.connect.assert_not_called()

    def test_changes_require_same_origin_and_confirm_header(self):
        for change in ({"Origin": "https://elsewhere.test"}, {"X-FaceID-Setup": ""}):
            response = self.client.post("/api/recorder", json={"action": "stop"},
                                        headers={**self.headers, **change})
            self.assertEqual(response.status_code, 403)
        self.socket.connect.assert_not_called()

    def test_helper_failure_cannot_report_success(self):
        for data in (b"", b"{\"running\":false}\n", b"x" * 8193, b"[]\n"):
            self.reply(data)
            self.assertEqual(self.client.get("/api/recorder", headers=self.headers).status_code, 503)
        self.reply(b'{"error":"low_space"}\n')
        response = self.client.post("/api/recorder", json={"action": "start"}, headers=self.headers)
        self.assertEqual((response.status_code, response.json()["detail"]), (409, "low_space"))
        self.socket.connect.side_effect = FileNotFoundError()
        self.assertEqual(self.client.get("/api/recorder", headers=self.headers).status_code, 503)

    def test_no_addon_recorder_routes(self):
        with patch.dict(os.environ, {"FACEID_EDITION": ""}):
            app = FastAPI()
            recorder_api.register(app)
            self.assertEqual(TestClient(app).get("/api/recorder").status_code, 404)
