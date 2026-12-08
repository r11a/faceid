from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.camera_profiles import CameraProfiles
from app.keep_open import KeepOpen
from app.native_source import NativeSource
from test_6100 import ONE, SHAPE, URL, watcher


def test_full_configuration_rejects_new_native_and_shadow_without_displacement(tmp_path):
    store = CameraProfiles(tmp_path / "profiles.json")
    store.add_direct_camera("yard", URL)
    store.add_direct_camera("side", URL)
    store.update("ahead", min_face_px=40, role="entry", observation_source="frigate_restream")
    with pytest.raises(ValueError, match="2"):
        store.set_wakeup("ahead", event_source="frigate", native_shadow=True)
    with pytest.raises(ValueError, match="2"):
        store.add_direct_camera("a", URL)
    assert store.direct_cameras() == ["side", "yard"]
    assert not store.get("ahead")["native_shadow"]
    store.remove_direct_camera("side")
    assert store.set_wakeup("ahead", native_shadow=True)["native_shadow"]


def test_legacy_over_capacity_keeps_existing_watchers_and_reports_waiting_camera(tmp_path):
    store = CameraProfiles(tmp_path / "profiles.json")
    store.add_direct_camera("yard", URL)
    store.add_direct_camera("side", URL)
    source = NativeSource(Mock(), SimpleNamespace(camera_profiles=store))
    source.sync()
    existing = dict(source.watchers)
    legacy = store._read()
    legacy["ahead"] = dict(legacy["side"])
    store._write(legacy)
    source.sync()
    assert source.watchers == existing
    assert source.report()["ahead"]["state"] == "capacity"
    store.remove_direct_camera("side")
    source.sync()
    assert set(source.watchers) == {"yard", "ahead"}


def test_default_recognized_event_allows_next_arrival():
    w, source = watcher()
    w.frame(ONE, SHAPE, 0, 0)
    w.frame(ONE, SHAPE, .25, .25)
    source.done.add(w.active)
    w.frame([], SHAPE, 2.3, 2.3)
    w.frame(ONE, SHAPE, 2.5, 2.5)
    w.frame(ONE, SHAPE, 2.75, 2.75)
    assert [s["kind"] for s in source.sent] == ["new", "end", "new"]


def test_keep_open_skips_native_but_preserves_frigate_shadow_reader(tmp_path):
    store = CameraProfiles(tmp_path / "profiles.json")
    store.add_direct_camera("native", URL)
    store.update("shadow", min_face_px=40, role="entry", observation_source="frigate_restream",
                 trust_local_video_network=True)
    store.set_wakeup("shadow", native_shadow=True)
    for camera in ("native", "shadow"):
        store.set_keep_open(camera, True)
    processor = SimpleNamespace(camera_profiles=store, camera_enabled=lambda _: True,
                                frigate=SimpleNamespace(_live_url=lambda _: URL))
    assert KeepOpen(processor).sources() == {"shadow": URL}
    store.set_keep_open("native", False)
    assert "native" in NativeSource(Mock(), processor).wanted()

def test_native_gpu_backoff_and_cpu_mode_honor_requested_decode(monkeypatch):
    import time
    from app import live_frames, native_source
    software = Mock()
    monkeypatch.setattr(native_source, "VaapiCapture", software)
    monkeypatch.setattr(live_frames, "render_device", lambda: "/dev/dri/renderD128")
    monkeypatch.setitem(live_frames._gpu, "retry_at", time.monotonic() + 30)
    generic = Mock()
    monkeypatch.setattr(live_frames.cv2, "VideoCapture", generic)
    for gpu, width in ((False, 0), (True, 1280)):
        native_source.native_capture(URL, (gpu, width, 5))
        software.assert_called_with(URL, width=width, step=5, device=None, checksum_option=False)
    generic.assert_not_called()


def test_watcher_rate_follows_live_decoder():
    w, _ = watcher(trigger_fps=8)
    w.reader = SimpleNamespace(gpu_decoding=False)
    assert w.rate() == 2
    w.reader.gpu_decoding = True
    assert w.rate() == 8


def test_removed_watcher_cannot_publish_detection_or_reacquire(tmp_path):
    import threading
    import numpy as np
    store = CameraProfiles(tmp_path / "profiles.json")
    store.add_direct_camera("door", URL)
    entered, resume = threading.Event(), threading.Event()
    def detect(_):
        entered.set()
        assert resume.wait(3)
        return ONE
    reader = Mock()
    reader.frame_record.return_value = {"image": np.zeros(SHAPE, dtype=np.uint8),
                                        "generation": 1, "sequence": 2, "arrived": 0.0}
    pool = Mock()
    pool.acquire_observation.return_value = reader
    observations = Mock()
    source = NativeSource(observations, SimpleNamespace(camera_profiles=store,
                          engine=SimpleNamespace(detect_faces=detect)), pool=pool)
    source.sync()
    old = source.watchers["door"]
    old.streak = 1
    thread = threading.Thread(target=old.run, daemon=True)
    thread.start()
    try:
        assert entered.wait(3)
        store.remove_direct_camera("door")
        source.sync()
    finally:
        resume.set()
        thread.join(3)
    assert not thread.is_alive()
    observations.sighting.assert_not_called()
    pool.acquire_observation.assert_called_once()
    pool.release_observation.assert_called_once_with("door")


def test_stopped_source_rejects_late_refresh(tmp_path):
    store = CameraProfiles(tmp_path / "profiles.json")
    store.add_direct_camera("door", URL)
    source = NativeSource(Mock(), SimpleNamespace(camera_profiles=store))
    source.sync()
    source.stop()
    source.sync()
    assert source.report() == {}

def test_removed_watcher_cannot_acquire_after_release(tmp_path):
    import threading
    store = CameraProfiles(tmp_path / "profiles.json")
    store.add_direct_camera("door", URL)
    pool = Mock()
    processor = SimpleNamespace(camera_profiles=store, engine=Mock())
    source = NativeSource(Mock(), processor, pool=pool)
    source.sync()
    old = source.watchers["door"]
    # Signal the instant the worker enters its first loop after testing stop_event.
    entered = threading.Event()
    clock_calls = 0
    def clock():
        nonlocal clock_calls
        clock_calls += 1
        if clock_calls == 2:
            entered.set()
        return 0
    source.clock = clock
    with old.dispatch_lock:
        thread = threading.Thread(target=old.run, daemon=True)
        thread.start()
        assert entered.wait(3)
        store.remove_direct_camera("door")
        source.sync()
    thread.join(3)
    assert not thread.is_alive()
    pool.acquire_observation.assert_not_called()
    pool.release_observation.assert_called_once_with("door")
