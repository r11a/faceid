"""Standalone setup and diagnostic results cannot substitute for live recognition proof."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import setup_api, setup_wizard as setup
from app.access1_admin import require_setup_admin
from app.camera_profiles import CameraProfiles
from app.frigate_api import FrigateAPI


def client_for(root):
    profiles = CameraProfiles(root / "camera_profiles.json")
    profiles.add_direct_camera("front", "rtsp://user:secret@192.168.1.20:554/main")
    walk = setup.WalkTest(clock=lambda: 1000)
    processor = SimpleNamespace(camera_profiles=profiles, frigate=FrigateAPI(""), setup_walk_test=walk)
    app = FastAPI()
    setup_api.register(app, {}, None, SimpleNamespace(persons=lambda: {"Alice": {"count": 3}}), processor, root)
    app.dependency_overrides[require_setup_admin] = lambda: "admin"
    return TestClient(app), processor


def test_blank_frigate_never_authenticates_or_requests():
    api = FrigateAPI("", username="user", password="secret")
    with patch.object(api.session, "request") as request, patch.object(api.session, "post") as login:
        assert api.config() is None
        assert api.connection_status()["configured"] is False
        request.assert_not_called()
        login.assert_not_called()


def test_direct_readiness_and_explicit_finish_override(tmp_path):
    client, processor = client_for(tmp_path)
    readiness = client.get("/api/setup/readiness").json()
    assert readiness["cameras"][0]["ready"] is True
    assert readiness["blockers"] == [{"camera": None, "reason": "walk_test_needed"}]
    assert client.post("/api/setup/complete", json={}).status_code == 409
    assert client.post("/api/setup/complete", json={"acknowledge_incomplete": "true"}).status_code == 409
    assert client.post("/api/setup/complete", json={"acknowledge_incomplete": True}).status_code == 200
    assert client.get("/api/setup/status").json()["incomplete_checks"] == readiness["blockers"]
    assert not processor.setup_walk_test.proven


def test_direct_probe_uses_saved_secret_without_returning_it(tmp_path):
    client, _ = client_for(tmp_path)
    with patch("app.setup_api.setup.probe_stream", return_value={"ok": True, "width": 1920, "height": 1080, "fps": 25, "codec": "h264"}) as probe:
        response = client.post("/api/setup/cameras/front/probe", json={})
    assert response.status_code == 200
    assert probe.call_args.args[0] == "rtsp://user:secret@192.168.1.20:554/main"
    assert "secret" not in response.text
    assert response.json()["box_matching"] is None


def test_diagnostic_timeline_does_not_prove_walk_test():
    walk = setup.WalkTest(clock=lambda: 1000)
    walk.start("front")
    walk.note_session("e", "front", "done", [{"stage": "recognition_complete"}])
    assert walk.status()["results"][0]["matched"] is True
    assert walk.status()["proven"] == []
    decision = SimpleNamespace(person="Alice", score=.9, margin=.2)
    walk.record_recognition("e", {"camera": "front", "start_time": 1000}, decision,
                            source="bounded_local_stream", observed_at=1000)
    assert walk.status()["proven"] == ["front"]
    assert walk.status()["results"][0]["person"] == "Alice"


def test_explicit_connection_clear_overrides_addon_options(tmp_path):
    cfg = {"frigate": {"url": "http://frigate:5000"}, "mqtt": {"host": "broker"}}
    setup.apply_setup(tmp_path, None, {"connection": {"frigate": {"url": ""}, "mqtt": {"host": ""}}})
    setup.merge_connection(cfg, tmp_path)
    assert not setup.frigate_configured(cfg)
    assert cfg["mqtt"]["host"] == ""


def test_standalone_history_rejected_and_unknown_full_image_not_fabricated(tmp_path):
    from app.gallery import Gallery
    from app.webui import build_app
    gallery = Gallery(tmp_path)
    gallery.unknown_clusters = Mock(return_value=[[{"id": "u", "event_id": "event"},
                                                  {"id": "v", "event_id": "event", "has_full": True}]])
    app = build_app({"faceid": {}, "frigate": {"url": ""}}, SimpleNamespace(), gallery,
                    SimpleNamespace(audit=None), tmp_path, tmp_path)
    client = TestClient(app)
    response = client.post("/api/backfill", json={"days": 2})
    assert response.status_code == 409
    images = client.get("/api/unknowns").json()[0]
    assert "full_url" not in images[0]
    assert images[1]["full_url"] == "media/unknowns/v_full.jpg"


def test_effective_configuration_reports_actual_precision():
    engine = SimpleNamespace(native_precision="f16")
    result = setup.effective_config({}, SimpleNamespace(), engine, None)
    assert result["engine"]["native_precision"] == "f16"


def test_walk_proof_expires_on_profile_change_and_remove_readd(tmp_path):
    profiles = CameraProfiles(tmp_path / "camera_profiles.json")
    url = "rtsp://192.168.1.20:554/main"
    profiles.add_direct_camera("front", url)
    walk = setup.WalkTest(clock=lambda: 1000, revision=lambda camera: setup.walk_profile_revision(profiles, camera))
    def prove():
        if walk.active("front"):
            walk.stop("front", walk.status()["started_at"])
        walk.start("front")
        walk.record_recognition("e", {"camera": "front", "start_time": walk.status()["started_at"]},
                                SimpleNamespace(person="Alice"), source="snapshot")
    prove()
    assert "front" in walk.proven
    profiles.set_role("front", "entry")
    assert "front" not in walk.proven
    # A configuration edit during an active test cannot earn proof for its new configuration.
    walk.record_recognition("new", {"camera": "front", "start_time": 1000}, SimpleNamespace(person="Alice"), source="snapshot")
    assert "front" not in walk.proven
    profiles.remove_direct_camera("front")
    profiles.add_direct_camera("front", url)
    assert "front" not in walk.proven
