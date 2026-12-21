"""Independent FaceID 7.6.16 regression cases. Run offline using the matching
FaceID test environment with the release root and tests on PYTHONPATH.
Uses only temporary files, synthetic detections and the bundled fake Access1.
"""
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import test_7616 as suite
from app import setup_wizard


@contextmanager
def scenario(case):
    fixture = case()
    try:
        fixture.setUp()
        yield fixture
    finally:
        try:
            fixture.tearDown()
        finally:
            fixture.doCleanups()


def interrupt_then_restore(t, cause):
    if cause == "disabled":
        t.a.enabled = False
    elif cause == "bad":
        t.a.failure = suite.DoorListError("bad")
    else:
        t.a.failure = ValueError("access1_http_" + cause)
    t.c._report_security_once()
    assert t.c.not_ready() is not None
    t.a.failure = None
    t.a.enabled = True
    assert t.c._report_security_once()
    assert t.c.not_ready() is None


@pytest.mark.parametrize("cause", ["bad", "401", "409", "422", "disabled"])
def test_old_queue_must_stay_cancelled_after_recovery(cause):
    with scenario(suite.Exchange) as t:
        t.assigned()
        assert t.c.enqueue(t.event()) is not None
        job = t.c._queue.get_nowait()  # Already picked up by a worker
        interrupt_then_restore(t, cause)
        t.c.present(job)
        assert len(t.a.calls) == 0


@pytest.mark.parametrize("cause", ["bad", "disabled"])
def test_stream_requires_fresh_evidence_after_recovery(cause):
    with scenario(suite.CameraTests) as t:
        t.mode("required")
        t.door_on()
        t.a.assign(t.camera)
        assert t.c._report_security_once()
        assert t.look(.5, t.ALICE) == []  # two pictures at 4 fps
        interrupt_then_restore(t, cause)
        assert t.look(.25, t.ALICE) == []  # one new picture is insufficient
        assert t.look(3, t.ALICE) == ["alice"]


def test_setup_rollback_preserves_revocations():
    with scenario(suite.Exchange) as t:
        t.assigned()
        setup_wizard.apply_setup(t.root, t.profiles, {"cameras": {"front": None}})
        t.c.door_use("front", False)
        assert not t.c.door_camera("front")
        setup_wizard.rollback(t.root)
        t.profiles.on_change()
        assert not t.c.door_camera("front")
        assert t.c._report_security_once()
        assert not t.c.door_camera("front")


def test_changing_the_source_cannot_move_door_authority():
    with scenario(suite.Exchange) as t:
        source = {"observation_source": "frigate_restream", "trust_local_video_network": True}
        setup_wizard.apply_setup(t.root, t.profiles, {"sources": {"front": source}, "streams": {"front": "front"}})
        t.assigned()
        try:
            setup_wizard.apply_setup(t.root, t.profiles, {"streams": {"front": "back_cam"}})
        except ValueError:
            assert t.profiles.get("front").get("restream_alias") != "back_cam"
            return
        t.profiles.on_change()
        assert not t.c.door_camera("front")
        assert t.c._report_security_once()
        assert not t.c.door_camera("front")


def test_one_unreadable_profile_is_not_a_revocation():
    with scenario(suite.Exchange) as t:
        t.assigned()
        previous = dict(t.a.assigned)
        pool_count = len(t.a.pools)
        t.profiles.path.write_text('{"front": null}', encoding="utf-8")
        t.c._report_security_once()
        assert t.a.assigned == previous
        assert len(t.a.pools) == pool_count
        assert t.c.not_ready() is not None


def test_import_does_not_silently_end_local_privacy():
    with scenario(suite.PermissionTests) as t:
        t.profiles.set_door_use("lobby", True, end_local_only=True)
        site = setup_wizard.export_site({}, t.path.parent, t.profiles, "7.6.16")
        t.profiles.set_door_use("lobby", False)
        assert t.mode("lobby") == "local_only"
        setup_wizard.import_site({}, t.path.parent, t.profiles, site, {"lobby", "front"}, apply=True)
        assert not t.profiles.door_grants()
        assert t.mode("lobby") == "local_only"


@pytest.mark.parametrize("delay", [0, 30])
def test_local_replacement_survives_bystander_departure(delay):
    with scenario(suite.CameraTests) as t:
        t.WHO = {"alice": 0, "bob": 1, "guard": 2}
        (t.gallery.persons_dir / "guard").mkdir(exist_ok=True)
        t.gallery.persons = lambda: {k: {"name": k.title()} for k in t.WHO}
        t.mode("local_only", rewake_seconds=delay)
        t.look(2, t.ALICE, ("guard", 600, True))
        t.look(3, t.ALICE)
        t.look(6, t.BOB)  # Bob replaces Alice, a different person from the guard
        t.look(12)
        assert t.w.wakes == 3
        assert sorted(t.people()) == ["Alice", "Bob", "Guard"]
        t.quiet()


def test_reviewed_but_empty_rows_cannot_enable_calibration(tmp_path):
    from fastapi.testclient import TestClient
    from app.webui import build_app
    rows = suite.CalibrationTests.rows(50, 50)
    for index, row in enumerate(rows):
        if index != 1:
            row["observations"] = []
    processor = Mock(match_thr=.5, match_margin=.08, unknown_thr=.35, min_confirmations=2,
                     camera_profiles=None, access_control=None)
    processor.audit.labeled_events.return_value = rows
    cfg = {"faceid": {}}
    with patch("app.webui.register_access1_routes"):
        client = TestClient(build_app(cfg, Mock(), Mock(), processor, tmp_path,
                                    Path(suite.__file__).parents[1] / "static"))
    report = client.get("/api/calibration").json()
    answer = client.post("/api/calibration/apply", json={"threshold": .44, "margin": .20})
    assert answer.status_code == 409
    assert not report["security_ready"]
    assert cfg == {"faceid": {}}
