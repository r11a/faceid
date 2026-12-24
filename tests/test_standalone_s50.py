"""Standalone 7.2.2-S5.0: the standalone shell on the 7.2.2 core.

Startup through the real main() for both recorder profiles, the Access1-guarded setup
routes, the session/build label, and the add-on (switch unset) staying exactly 7.2.2.
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient

from app import VERSION, edition, site_setup
from app import main as main_module
from app import setup_wizard as setup
from app.frigate_api import FrigateAPI
from app.standalone_auth import Access1Boundary, SessionVerifier

TOKEN = "c" * 64
ORIGIN = "https://door.example"
FACEID = "https://door.example:8600"
ADMIN = {"username": "admin", "role": "system_admin"}
GUARD = {"username": "gate", "role": "guard"}
CONFIG = {
    "frigate": {"url": "https://127.0.0.1:8971", "username": "faceid_viewer", "password": "secret",
                "verify_tls": False},
    "mqtt": {"host": "127.0.0.1", "port": 1883, "user": "", "password": ""},
    "faceid": {"backend": "openvino_gpu", "liveness_enabled": True, "match_threshold": 0.5,
               "min_confirmations": 2, "camera_graph": {}},
}


def start(root, env):
    """One start through the real main() with the given edition environment.
    Returns (FrigateAPI call, standalone serve mock, uvicorn.run mock, processor)."""
    engine = SimpleNamespace(faces=lambda image: [], active_backend="openvino_cpu", native_device="CPU",
                             cpu_threads=0, cpu_allow_spinning=False)
    created = {}

    def processor_factory(*args, **kwargs):
        processor = real_processor(*args, **kwargs)
        created["processor"] = processor
        return processor

    real_processor = main_module.EventProcessor
    with patch.dict(os.environ, env), \
            patch("app.diagnostic_mode.DIAGNOSTIC_ONLY", False), \
            patch.object(main_module, "DIAGNOSTIC_ONLY", False), \
            patch.object(main_module, "OPENVINO_TEST_BUILD", False), \
            patch.object(main_module, "BASE", root), \
            patch.object(main_module, "FaceEngine", return_value=engine), \
            patch.object(main_module, "FrigateAPI", wraps=FrigateAPI) as frigate, \
            patch.object(main_module, "EventProcessor", side_effect=processor_factory), \
            patch.object(real_processor, "start"), \
            patch("app.access1.Access1Integration"), \
            patch.object(setup.GeometryMonitor, "start"), \
            patch.object(main_module, "start_auto_backup"), patch.object(main_module, "EngineWatch"), \
            patch("app.keep_open.KeepOpen.start"), \
            patch("app.standalone_auth.serve") as serve, \
            patch.object(main_module.os, "_exit", side_effect=SystemExit(0)) as leave, \
            patch.object(main_module.uvicorn, "run") as run:
        try:
            main_module.main()
        except SystemExit:
            pass   # os._exit after the standalone server stops; never returns in the field
    return frigate.call_args, serve, run, leave, created["processor"]


def install(root):
    (root / "config.yaml").write_text(yaml.safe_dump(CONFIG), encoding="utf-8")
    (root / "data").mkdir()


def guarded(app):
    """The served app behind the real Access1 boundary with a fake session check."""
    users = {TOKEN: ADMIN, "g" * 64: GUARD}
    verifier = SessionVerifier(ORIGIN, "unused", fetch=lambda token: users.get(token))
    return TestClient(Access1Boundary(app, verifier, faceid_origin=FACEID,
                                      login_url=ORIGIN + "/standalone/login"), base_url=FACEID)


ADMIN_HEADERS = {"cookie": "__Host-access1=" + TOKEN}
WRITE_HEADERS = {**ADMIN_HEADERS, "origin": FACEID, "x-faceid-setup": "1",
                 "content-type": "application/json"}


class StartupTests(unittest.TestCase):
    def test_external_recorder_runs_without_frigate_or_broker_behind_the_access1_login(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install(root)
            frigate, serve, run, leave, processor = start(
                root, {"FACEID_EDITION": "standalone", "FACEID_RECORDER": "external"})
        # Leftover Frigate/MQTT settings are not used with an external recorder.
        self.assertEqual(frigate.args[0], "")
        self.assertFalse(processor.frigate.configured)
        self.assertEqual(processor.cfg["mqtt"]["host"], "")
        self.assertEqual(processor.setup_missing, [])
        # The UI is served only through the Access1 login, never the open add-on port.
        serve.assert_called_once()
        self.assertEqual(serve.call_args.args[1], 8600)
        run.assert_not_called()
        leave.assert_called_once_with(0)

    def test_frigate_profile_keeps_frigate_and_broker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install(root)
            frigate, serve, run, _, processor = start(
                root, {"FACEID_EDITION": "standalone", "FACEID_RECORDER": "frigate"})
        self.assertEqual(frigate.args[0], "https://127.0.0.1:8971")
        self.assertTrue(processor.frigate.configured)
        self.assertEqual(processor.cfg["mqtt"]["host"], "127.0.0.1")
        serve.assert_called_once()
        run.assert_not_called()

    def test_addon_start_is_unchanged_without_the_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install(root)
            env = {"FACEID_EDITION": "", "FACEID_RECORDER": "external"}
            frigate, serve, run, leave, processor = start(root, env)
        # FACEID_RECORDER alone means nothing in the add-on.
        self.assertEqual(frigate.args[0], "https://127.0.0.1:8971")
        serve.assert_not_called()
        leave.assert_not_called()
        run.assert_called_once()
        self.assertIs(run.call_args.kwargs.get("proxy_headers"), False)


class RouteTests(unittest.TestCase):
    def served(self, env):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        install(root)
        self.env = patch.dict(os.environ, env)
        _, serve, run, _, processor = start(root, env)
        self.env.start()
        self.addCleanup(self.env.stop)
        app = serve.call_args.args[0] if serve.called else run.call_args.args[0]
        return app, processor

    def test_session_names_the_standalone_build_and_recorder(self):
        app, _ = self.served({"FACEID_EDITION": "standalone", "FACEID_RECORDER": "external"})
        client = guarded(app)
        value = client.get("/api/session", headers=ADMIN_HEADERS).json()
        self.assertEqual((value["edition"], value["build"], value["recorder"]),
                         ("standalone", edition.STANDALONE_BUILD, "external"))
        self.assertEqual(value["name"], "admin")
        self.assertEqual(edition.build(), edition.STANDALONE_BUILD)

    def test_setup_routes_need_an_access1_administrator(self):
        app, _ = self.served({"FACEID_EDITION": "standalone", "FACEID_RECORDER": "external"})
        client = guarded(app)
        self.assertEqual(client.get("/api/setup/connections/test").status_code, 401)
        self.assertEqual(client.get("/api/setup/connections/test",
                                    headers={"cookie": "__Host-access1=" + "g" * 64}).status_code, 403)
        result = client.get("/api/setup/connections/test", headers=ADMIN_HEADERS).json()
        self.assertFalse(result["applicable"])
        # The camera search answers; Frigate actions refuse in external NVR mode.
        self.assertEqual(client.get("/api/setup/site/storage", headers=ADMIN_HEADERS).status_code, 409)
        discovered = client.get("/api/setup/discover", headers=ADMIN_HEADERS).json()
        self.assertEqual((discovered["system"]["edition"], discovered["system"]["recorder"]),
                         ("standalone", "external"))
        # Writes need the setup confirm header and the FaceID origin.
        body = json.dumps({"candidate": "x"})
        self.assertEqual(client.post("/api/setup/site/native", content=body,
                                     headers={**ADMIN_HEADERS, "content-type": "application/json"}).status_code, 403)

    def test_checked_nvr_channel_becomes_a_faceid_only_camera(self):
        app, processor = self.served({"FACEID_EDITION": "standalone", "FACEID_RECORDER": "external"})
        client = guarded(app)
        found = {"ip": "10.0.0.160", "channel": 1, "at": time.monotonic(),
                 "streams": {"main": {"url": "rtsp://user:pw@10.0.0.160:554/Streaming/Channels/101"}}}
        with patch.object(site_setup, "candidate", return_value=found):
            response = client.post("/api/setup/site/native", content=json.dumps({"candidate": "k"}),
                                   headers=WRITE_HEADERS)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["camera"], "nvr_10_0_0_160_ch1")
        self.assertIn("nvr_10_0_0_160_ch1", processor.camera_profiles.direct_cameras())
        # The stream address stays inside FaceID.
        self.assertNotIn("rtsp://", json.dumps(processor.camera_profiles.all()))
        listed = client.get("/api/setup/native", headers=ADMIN_HEADERS).json()
        self.assertIn("nvr_10_0_0_160_ch1", listed["direct_cameras"])

    def test_addon_has_no_standalone_routes_or_fields(self):
        app, _ = self.served({"FACEID_EDITION": "", "FACEID_RECORDER": ""})
        client = TestClient(app)
        self.assertNotIn("edition", client.get("/api/session").json())
        for path in ("/api/setup/site/scan", "/api/setup/connections/test", "/api/recorder"):
            self.assertEqual(client.get(path).status_code, 404, path)
        self.assertEqual(edition.build(), VERSION)
        system = setup.discover(CONFIG, None)["system"]
        self.assertNotIn("edition", system)

    def test_standalone_has_no_ha_roles_or_messaging_bots(self):
        # HA roles need Home Assistant users; the bots need internet. The add-on keeps both.
        paths = ("/api/access/policy", "/api/access/users", "/api/bots", "/api/bots/registrations")
        app, _ = self.served({"FACEID_EDITION": "standalone", "FACEID_RECORDER": "external"})
        client = guarded(app)
        for path in paths:
            self.assertEqual(client.get(path, headers=ADMIN_HEADERS).status_code, 404, path)
        self.assertFalse(client.get("/api/session", headers=ADMIN_HEADERS).json()["enforced"])
        app, _ = self.served({"FACEID_EDITION": "", "FACEID_RECORDER": ""})
        routes = {route.path for route in app.routes}
        self.assertTrue(set(paths) <= routes)


class UpgradeFromS4Tests(unittest.TestCase):
    """Files written by S4.4/S4.5 (6.9.4 core), opened by the 7.2.2 code in this build."""
    NVR, DOOR = "nvr_10_0_0_160_ch1", "Enterance"
    NVR_ID, DOOR_ID = "6f1b3b8e-0d38-4c43-9a7a-2f6b1d1c8a01", "0c7e2d55-5b1e-4a8e-8f0e-6f7c9d3b2a10"
    URL = "rtsp://viewer:pw@10.0.0.160:554/Streaming/Channels/101"

    def s4_profiles(self, root):
        common = {"min_face_px": 48, "role": "entry", "mode": "standard", "liveness_mode": "required",
                  "recognition_mode": "event", "roi": [0.0, 0.0, 1.0, 1.0], "enabled": True, "trigger_fps": 4.0}
        profiles = {
            # S4.4 add_direct_camera, with S4.4's registration id and S4.5's two-person setting.
            self.NVR: {**common, "observation_source": "direct_rtsp", "direct_rtsp_url": self.URL,
                       "trust_local_video_network": True, "event_source": "native", "native_shadow": False,
                       "direct_camera": True, "direct_camera_id": self.NVR_ID, "native_tracking_mode": "observe"},
            # A Frigate camera with FaceID measuring in shadow (no end time before 6.12.1).
            self.DOOR: {**common, "observation_source": "frigate_restream", "trust_local_video_network": True,
                        "event_source": "frigate", "native_shadow": True},
        }
        path = root / "camera_profiles.json"
        path.write_text(json.dumps(profiles), encoding="utf-8")
        return path

    def test_faceid_only_camera_and_shadow_after_upgrade(self):
        from app.camera_profiles import CameraProfiles
        with tempfile.TemporaryDirectory() as tmp:
            profiles = CameraProfiles(self.s4_profiles(Path(tmp)), default_min_face_px=48)
            # 7.2.2 startup: a shadow without an end time is switched off; nothing else changes.
            self.assertEqual(profiles.expire_shadows(), [self.DOOR])
            self.assertEqual(profiles.direct_cameras(), [self.NVR])
            nvr = profiles.get(self.NVR)
            self.assertEqual((nvr["event_source"], nvr["observation_source"]), ("native", "direct_rtsp"))
            profile, url, _ = profiles.observation_config(self.NVR)
            self.assertEqual(url, self.URL)
            self.assertFalse(profiles.get(self.DOOR)["native_shadow"])
            self.assertEqual(profiles.get(self.DOOR)["event_source"], "frigate")
            self.assertNotIn("rtsp://", json.dumps(profiles.all()))

    def test_access1_camera_ids_survive_the_upgrade(self):
        import sqlite3
        import threading
        from contextlib import contextmanager
        from unittest.mock import Mock
        from app.access1 import Access1Integration
        from app.camera_profiles import CameraProfiles

        class Audit:
            def __init__(self, path): self.path = path
            @contextmanager
            def _connection(self):
                con = sqlite3.connect(self.path)
                try:
                    with con: yield con
                finally: con.close()

        class Gallery:
            assignment_lock = threading.RLock()
            def persons(self): return {}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # The S4.4 connector file: Frigate catalogue ids plus the direct camera's registration id.
            saved = {"instance_id": "3d1f0c55-1a2b-4c3d-8e9f-0a1b2c3d4e5f",
                     "cameras": {self.NVR: self.NVR_ID, self.DOOR: self.DOOR_ID},
                     "frigate_catalogue": {"source": None, "ids": {self.DOOR: self.DOOR_ID}}}
            (root / "access1.json").write_text(json.dumps(saved), encoding="utf-8")
            processor = Mock(setup_walk_test=None)
            processor.camera_profiles = CameraProfiles(self.s4_profiles(root), default_min_face_px=48)
            processor.camera_enabled.return_value = True
            # External NVR profile: no Frigate address.
            processor.frigate.base = ""
            integration = Access1Integration(root, Audit(root / "audit.db"), gallery=Gallery(), processor=processor)
            self.assertEqual(integration.config["instance_id"], saved["instance_id"])
            listed = {entry["name"]: entry["id"] for entry in integration.directory()["cameras"]}
            self.assertEqual(listed, {self.NVR: self.NVR_ID})
            # The Frigate camera's id is kept for when Frigate is used again.
            self.assertEqual(integration.config["cameras"][self.DOOR], self.DOOR_ID)
            self.assertEqual(integration.config["direct_cameras"], [self.NVR])
            # Frigate profile later: the same door id comes back from Frigate's catalogue.
            processor.frigate.base = "https://127.0.0.1:8971"
            response = Mock(status_code=200)
            response.json.return_value = {"cameras": {self.DOOR: {}}}
            processor.frigate.request.return_value = response
            listed = {entry["name"]: entry["id"] for entry in integration.directory()["cameras"]}
            self.assertEqual(listed, {self.NVR: self.NVR_ID, self.DOOR: self.DOOR_ID})


if __name__ == "__main__":
    unittest.main()
