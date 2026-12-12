import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import test_engine

from app.camera_profiles import CameraProfiles
from app.keep_open import KeepOpen
from app.live_frames import LiveFrameReader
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
    from app import live_frames, native_source
    software = Mock()
    monkeypatch.setattr(native_source, "VaapiCapture", software)
    monkeypatch.setattr(live_frames, "render_device", lambda: "/dev/dri/renderD128")
    key = live_frames._gpu_source(URL, '/dev/dri/renderD128')
    monkeypatch.setitem(live_frames._gpu_failures, key, (0, time.monotonic() + 30))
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


def _set_watcher_frame(reader, *, generation, sequence):
    with reader.lock:
        reader.state = 'streaming'
        reader.generation = generation
        reader.decoded = {'generation': generation, 'sequence': sequence, 'arrived': time.monotonic(),
                          'pts_ms': 100 * sequence, '_structured': True,
                          'image': np.full((108, 192, 3), sequence, dtype=np.uint8)}


def test_native_reads_the_latest_frame_after_real_inference_wait(monkeypatch):
    w, source = watcher()
    source.clock, source.wall = time.monotonic, time.time
    engine = test_engine.EngineTests().make_engine()
    source.processor = SimpleNamespace(engine=engine)
    w.reader = LiveFrameReader(URL)
    _set_watcher_frame(w.reader, generation=1, sequence=1)
    seen = []
    dispatched = threading.Event()

    def detect(image):
        seen.append(int(image[0, 0, 0]))
        return []

    monkeypatch.setattr(engine, '_detect_faces', detect)
    monkeypatch.setattr(w, 'frame', lambda *args: dispatched.set())
    worker = threading.Thread(target=w.run, daemon=True)
    try:
        with engine.model_work():
            worker.start()
            with engine._lock._condition:
                assert engine._lock._condition.wait_for(lambda: engine._lock._live_waiters == 1, timeout=2)
            _set_watcher_frame(w.reader, generation=2, sequence=2)
        assert dispatched.wait(2)
    finally:
        w.stop_event.set()
        worker.join(2)
    assert seen == [2]


@pytest.mark.parametrize('invalidated', ['generation', 'age', 'backend'])
def test_native_does_not_dispatch_invalidated_detection(monkeypatch, invalidated):
    w, source = watcher()
    now = [100.0]
    monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    source.clock, source.wall = time.monotonic, time.time
    engine = test_engine.EngineTests().make_engine()
    source.processor = SimpleNamespace(engine=engine)
    w.reader = LiveFrameReader(URL)
    w.frame(ONE, SHAPE, 99.9, 99.9)
    w.last_frame = (1, 1)
    _set_watcher_frame(w.reader, generation=1, sequence=2)
    entered, resume, processed = threading.Event(), threading.Event(), threading.Event()

    def detect(_):
        entered.set()
        assert resume.wait(2)
        return [SimpleNamespace(bbox=np.array([90, 40, 145, 95]))]

    def note_frame(original):
        def done(*args):
            try:
                original(*args)
            finally:
                w.stop_event.set()
                processed.set()
        return done

    monkeypatch.setattr(engine, '_detect_faces', detect)
    monkeypatch.setattr(w, 'frame', note_frame(w.frame))
    monkeypatch.setattr(w, 'no_frame', note_frame(w.no_frame))
    worker = threading.Thread(target=w.run, daemon=True)
    worker.start()
    try:
        assert entered.wait(2)
        if invalidated == 'generation':
            _set_watcher_frame(w.reader, generation=2, sequence=3)
        elif invalidated == 'age':
            now[0] += 1.01
        else:
            engine.backend_generation += 1
        resume.set()
        assert processed.wait(2)
    finally:
        resume.set()
        w.stop_event.set()
        worker.join(2)
    assert source.sent == []


def test_native_starts_a_new_streak_after_reconnect(monkeypatch):
    w, source = watcher()
    source.clock, source.wall = time.monotonic, time.time
    engine = test_engine.EngineTests().make_engine()
    source.processor = SimpleNamespace(engine=engine)
    w.reader = LiveFrameReader(URL)
    w.frame(ONE, SHAPE, 0, 0)
    w.frame(ONE, SHAPE, .25, .25)
    source.sent.clear()
    w.last_frame = (1, 1)
    _set_watcher_frame(w.reader, generation=2, sequence=2)
    monkeypatch.setattr(engine, '_detect_faces', lambda _: [SimpleNamespace(bbox=np.array([90, 40, 145, 95]))])
    real_frame = w.frame

    def dispatch(*args):
        real_frame(*args)
        w.stop_event.set()

    monkeypatch.setattr(w, 'frame', dispatch)
    worker = threading.Thread(target=w.run, daemon=True)
    worker.start()
    worker.join(2)
    w.stop_event.set()
    assert not worker.is_alive()
    assert [(s['kind'], s['reason']) for s in source.sent] == [('end', 'stream_generation_changed')]
    assert len(w.people) == 1 and w.people[0].streak == 1


def test_removed_watcher_cannot_publish_detection_or_reacquire(tmp_path):
    store = CameraProfiles(tmp_path / "profiles.json")
    store.add_direct_camera("door", URL)
    entered, resume = threading.Event(), threading.Event()
    def detect(_):
        entered.set()
        assert resume.wait(3)
        return ONE
    reader = Mock()
    reader.frame_record.return_value = {"image": np.zeros(SHAPE, dtype=np.uint8),
                                        "generation": 1, "sequence": 2, "arrived": time.monotonic()}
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
