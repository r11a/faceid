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
from app.native_source import CONFIRM_FPS, NativeSource
from test_6100 import ONE, SHAPE, URL, watcher


def test_full_configuration_rejects_new_native_and_shadow_without_displacement(tmp_path):
    store = CameraProfiles(tmp_path / "profiles.json")
    store.add_direct_camera("yard", URL)
    store.add_direct_camera("side", URL)
    store.add_direct_camera("lobby", URL)
    store.update("ahead", min_face_px=40, role="entry", observation_source="frigate_restream")
    with pytest.raises(ValueError, match="3"):
        store.set_wakeup("ahead", event_source="frigate", native_shadow=True)
    with pytest.raises(ValueError, match="3"):
        store.add_direct_camera("a", URL)
    assert store.direct_cameras() == ["lobby", "side", "yard"]
    assert not store.get("ahead")["native_shadow"]
    store.remove_direct_camera("side")
    assert store.set_wakeup("ahead", native_shadow=True)["native_shadow"]


def test_legacy_over_capacity_keeps_existing_watchers_and_reports_waiting_camera(tmp_path):
    store = CameraProfiles(tmp_path / "profiles.json")
    store.add_direct_camera("yard", URL)
    store.add_direct_camera("side", URL)
    store.add_direct_camera("lobby", URL)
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
    assert set(source.watchers) == {"yard", "ahead", "lobby"}


def test_default_recognized_event_allows_next_arrival():
    w, source = watcher()
    w.frame(ONE, SHAPE, 0, 0)
    w.frame(ONE, SHAPE, .25, .25)
    source.done.add(w.active)
    w.frame([], SHAPE, 2.3, 2.3)
    w.frame(ONE, SHAPE, 2.5, 2.5)
    assert [s["kind"] for s in source.sent] == ["new", "update", "end", "new"]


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


@pytest.mark.parametrize('gpu,configured,peak', [(False, 8, 2), (True, 8, 8), (True, 1.5, 1.5), (True, 1, 1)])
def test_idle_rate_recovers_and_the_first_face_is_sampled_at_once(gpu, configured, peak):
    w, source = watcher(trigger_fps=configured)
    w.reader = SimpleNamespace(gpu_decoding=gpu)
    for t in (0, 1):
        w.frame([], SHAPE, t, t)
        assert w.rate() == peak
    w.frame([], SHAPE, 2, 2)
    assert w.report()['fps'] == 1
    assert source.released == ['door']
    w.frame(ONE, SHAPE, 3, 3)
    assert w.active is not None and w.rate() == max(peak, CONFIRM_FPS)
    source.done.add(w.active)
    assert w.rate() == peak


def test_idle_ends_on_small_face_or_interrupted_absence():
    w, source = watcher()
    for t in (0, 1, 2):
        w.frame([], SHAPE, t, t)
    w.frame([SimpleNamespace(bbox=[10, 10, 30, 30])], SHAPE, 3, 3)
    assert w.rate() == 2 and not w.people
    for t in (4, 5, 6):
        w.frame([], SHAPE, t, t)
    assert w.rate() == 1
    w.no_frame(6.5)
    assert w.rate() == 2 and w.empty_since is None
    assert source.released == ['door', 'door']


def test_scheduler_stall_breaks_face_continuity_without_rearming():
    w, source = watcher()
    w.frame(ONE, SHAPE, 0, 0)
    w.frame(ONE, SHAPE, 2, 2)
    w.frame(ONE, SHAPE, 2.5, 2.5)
    w.frame(ONE, SHAPE, 5, 5)
    assert [event['kind'] for event in source.sent] == ['new', 'end', 'new', 'update', 'end', 'new']
    assert len({event['id'] for event in source.sent if event['kind'] == 'new'}) == 3
    assert not source.released and w.people[0].streak == 1


def _set_watcher_frame(reader, *, generation, sequence):
    with reader.lock:
        reader.state = 'streaming'
        reader.generation = generation
        reader.decoded = {'generation': generation, 'sequence': sequence, 'arrived': time.monotonic(),
                          'pts_ms': 100 * sequence, '_structured': True,
                          'image': np.full((108, 192, 3), sequence, dtype=np.uint8)}


@pytest.mark.parametrize('invalid,expected', [(None, 8), ('aged', 13), ('generation', 13),
                                               ('pts', 13), ('multiple', 13)])
def test_pending_local_only_holds_one_fresh_image_through_gpu_wait(monkeypatch, invalid, expected):
    from concurrent.futures import ThreadPoolExecutor
    w, source = watcher(liveness_mode='local_only')
    source.clock = time.monotonic
    engine = test_engine.EngineTests().make_engine()
    engine.native_device = 'GPU.0'
    source.processor = SimpleNamespace(engine=engine, events={})
    w.reader = LiveFrameReader(URL)
    monkeypatch.setattr(LiveFrameReader, "gpu_decoding", True)
    now = time.monotonic()
    w.frame(ONE, SHAPE, now-.25, 100)
    w.last_frame, w.last_pts = (1,7), 700
    state = dict(direct_local=True, local_only=True, local_sample_at=w.last_frame_at,
                 decision=SimpleNamespace(observations=[{'status':'recognized_candidate'}]))
    source.processor.events[w.active] = state
    if invalid == 'multiple':
        w._single_frame = False
    _set_watcher_frame(w.reader, generation=1, sequence=8)
    if invalid == 'pts':
        w.reader.decoded['pts_ms'] = 700
    if invalid == 'aged':
        w.reader.decoded['arrived'] -= .65
        w.last_frame_at -= .65
        state['local_sample_at'] = w.last_frame_at
    monkeypatch.setattr(engine, '_detect_faces', lambda image: [int(image[0,0,0])])
    def detect():
        with engine.local_gpu_work(pending=True):
            return w._detect(engine, confirming=True)
    with ThreadPoolExecutor(1) as pool:
        with engine.model_work():
            result = pool.submit(detect)
            with engine._lock._condition:
                assert engine._lock._condition.wait_for(lambda:engine._lock._live_waiters == 1,timeout=2)
            _set_watcher_frame(w.reader, generation=2 if invalid == 'generation' else 1, sequence=13)
        record, faces, _ = result.result(timeout=2)
    assert faces == [expected]
    assert bool(record.get('buffered_followup')) == (expected == 8)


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
    source.sent.clear()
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
    assert not [event for event in source.sent if event['kind'] != 'end']
    source.observations.local_frame.assert_not_called()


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
    assert [(s['kind'], s['reason']) for s in source.sent] == [('end', 'stream_unavailable'), ('new', None)]   # the gap ends it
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


def test_idle_motion_only_advances_detection_and_never_counts_as_a_face():
    w, source = watcher(trigger_fps=2)
    image = np.zeros((1080,1920,3), np.uint8)
    for t in (0,1,2):
        w.frame([], image.shape, t, t, image)
    assert not w._motion_hint(image.copy())
    image[300:520, 400:590] = 128
    assert w._motion_hint(image)
    assert not source.sent and w.active is None and not w.people
    assert w._motion_hint(image[:540])
    w.frame(ONE, SHAPE, 2.5, 2.5)
    assert [event['kind'] for event in source.sent] == ['new']    # only a face opens a sighting

def test_idle_wait_respects_explicit_ceiling_and_stops_on_motion():
    w, _ = watcher(trigger_fps=2)
    w.reader = Mock(gpu_decoding=True)
    image = np.zeros((120,160,3), np.uint8)
    for t in (0,1,2):
        w.frame([], image.shape, t, t, image)
    w.reader.frame_record.return_value = {'image':image+80}
    w.stop_event = Mock()
    w.stop_event.wait.return_value = False
    w._wait_next(2, lambda:2.1)
    assert w.stop_event.wait.call_count == 1
    assert w.stop_event.wait.call_args.args[0] == pytest.approx(.4)
    w.fps = 1
    w.stop_event.wait.reset_mock()
    w._wait_next(2, lambda:2.1)
    assert w.stop_event.wait.call_args.args[0] == pytest.approx(.9)


@pytest.mark.parametrize("motion,expected", [(True, 2.625), (False, 3.0)])
def test_idle_local_gpu_catches_late_motion_without_requesting_evidence(motion, expected):
    w, source = watcher(trigger_fps=2, liveness_mode='local_only')
    source.processor = SimpleNamespace(engine=SimpleNamespace(native_device='GPU.0'))
    now = [2.1]
    image = np.zeros((120, 160, 3), np.uint8)
    for t in (0, 1, 2):
        w.frame([], image.shape, t, t, image)

    class Reader:
        gpu_decoding = True

        def motion_image(self):
            return image + 80 if motion and now[0] > 2.5 else image

    w.reader = Reader()
    w.stop_event = Mock()
    w.stop_event.wait.side_effect = lambda delay: now.__setitem__(0, now[0] + delay)
    w._wait_next(2, lambda: now[0])
    assert now[0] == pytest.approx(expected)
    assert w._motion_wake is motion
    assert not source.sent and not w.people


def test_native_pool_admits_three_simultaneous_observations(monkeypatch):
    from app.live_frames import LiveFramePool

    monkeypatch.setattr(LiveFrameReader, "start", lambda self: None)
    for pool, limit in [(NativeSource(Mock(), Mock()).pool, 3), (LiveFramePool(), 2)]:
        cameras = ("axis", "bell", "lobby", "yard")
        try:
            readers = [pool.acquire_observation(name, URL + name) for name in cameras[:limit]]
            assert all(isinstance(reader, LiveFrameReader) for reader in readers)
            assert pool.acquire_observation(cameras[limit], URL + cameras[limit]) is None
            assert pool.readers == dict(zip(cameras[:limit], readers))
            pool.release_observation("axis")
            assert pool.acquire_observation(cameras[limit], URL + cameras[limit]) is not None
        finally:
            pool.close()


def test_motion_previews_are_bounded_and_discarded_on_stream_reset():
    reader = LiveFrameReader(URL)
    assert not reader.motion_enabled
    reader.motion_enabled = True
    gray = reader._motion_preview(np.zeros((1440, 1920, 3), dtype=np.uint8))
    assert gray.shape == (480, 640)
    for n in range(30):
        reader._motion_frames.append((reader.generation, n, gray))
    assert len(reader.motion_path(0, 29, reader.generation)) == 20
    assert not reader.motion_path(0, 29, reader.generation+1)
    reader.invalidate_clock('startup_draining')
    assert not reader._motion_frames


def test_motion_path_rejects_gaps_and_a_different_destination():
    from app.native_source import _continuous_motion
    rng = np.random.default_rng(758)
    patch = rng.integers(0, 255, (120, 90, 3), dtype=np.uint8)
    path = []
    for i in range(13):
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        x = 300 + 42*i
        frame[300:420, x:x+90] = patch
        path.append((i*.12, LiveFrameReader._motion_preview(frame)))
    start, end = (300, 300, 390, 420), (804, 300, 894, 420)
    assert _continuous_motion(path, start, end, frame.shape) == 'continuous'
    assert _continuous_motion(path[:3]+path[5:], start, end, frame.shape) == 'gap'
    assert _continuous_motion(path, start, (750, 300, 840, 420), frame.shape) == 'destination'


def test_gpu_confirmation_is_bounded_and_stops_on_loss_or_decision():
    w, src = watcher(trigger_fps=2, liveness_mode='local_only')
    engine = SimpleNamespace(native_device="GPU.0")
    src.processor = SimpleNamespace(engine=engine)
    src.clock = lambda: 10.1
    w.reader = SimpleNamespace(gpu_decoding=True)
    assert w.rate() == 2
    w.frame(ONE, SHAPE, 10, 100)
    assert w.rate() == 6
    src.done.add(w.active)
    assert w.rate() == 2
    src.done.clear()
    engine.native_device = "CPU"
    assert w.rate() == 2
    engine.native_device = "GPU.0"
    w.reader.gpu_decoding = False
    assert w.rate() == 2
    w.reader.gpu_decoding = True
    src.clock = lambda: 11.6
    assert w.rate() == 2
    w.frame([], SHAPE, 11, 101)
    assert w.rate() == 2


def test_confirmation_does_not_repeat_on_a_frozen_or_missing_frame():
    w, src = watcher(trigger_fps=2, liveness_mode='local_only')
    src.processor = SimpleNamespace(engine=SimpleNamespace(native_device='GPU'))
    src.clock = lambda: 1.1
    w.reader = SimpleNamespace(gpu_decoding=True)
    w.frame(ONE, SHAPE, 1, 100)
    assert w.rate() == 6
    w.no_frame(1.1)
    assert w.rate() == 2
    w.frame(ONE, SHAPE, 1.2, 100.2)
    w.frame(ONE, SHAPE, 1.4, 100.4)
    w.frame(ONE, SHAPE, 1.6, 100.6)
    assert w.rate() == 2
    w.end('stream_unavailable')
    assert w.rate() == 2


def test_reader_readiness_does_not_evaluate_scene_before_scheduler(monkeypatch):
    reader = LiveFrameReader(URL)
    _set_watcher_frame(reader, generation=3, sequence=4)
    reader.decoded.pop('_structured')
    inspect = Mock(return_value={'detail':'low_detail'})
    monkeypatch.setattr('app.live_frames.frame_detail', inspect)
    assert reader.frame_key() == (3, 4)
    inspect.assert_not_called()
    assert reader.frame_record() is None
    inspect.assert_called_once()
    reader.generation += 1
    assert reader.frame_key() is None
