"""6.12.1: recognition first in the model queue, shadow with a time limit, scheduler
diagnostics, the 30 s note only when the window ran out, the decoder in use."""
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from app import engine as engine_module, event_sources
from app.camera_profiles import CameraProfiles, native_settings, shadow_until
from app.engine import FaceEngine, InferenceLock
from app.live_frames import decoder_kind
from app.liveness import LivenessDetector
from app.native_source import NativeSource, Watcher
from app.recognition_capture import READER_SAMPLE, _scheduler_snapshot
from app.resources import camera_tag
from app.stream_observation import StreamObservations
from app.vaapi_source import VaapiCapture
import test_setup_startup as startup_tests

URL = 'rtsp://u:p@10.0.0.160:554/Streaming/Channels/101'
SHADOW_KEYS = ('native_shadow', 'native_shadow_until', 'native_shadow_hours')


def wait_for(condition, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError('condition not reached')
        time.sleep(0.002)


class SchedulerTest(unittest.TestCase):
    def hold(self, lock, held, release, camera='-'):
        with camera_tag(camera), lock('detect'):
            held.set()
            release.wait(3)

    def test_recognition_goes_before_a_waiting_wakeup_check(self):
        lock = InferenceLock(wakeup_max_wait=5)
        held, release, order = threading.Event(), threading.Event(), []

        def wakeup():
            with lock.wakeup_work(), lock('detect'):
                order.append('wakeup')

        def recognition():
            with lock('detect'):
                order.append('recognition')
        with ThreadPoolExecutor(3) as pool:
            first = pool.submit(self.hold, lock, held, release)
            self.assertTrue(held.wait(1))
            checks = pool.submit(wakeup)
            wait_for(lambda: len(lock._queue) == 1)
            samples = pool.submit(recognition)
            wait_for(lambda: len(lock._queue) == 2)
            release.set()
            for future in (first, checks, samples):
                future.result(timeout=3)
        self.assertEqual(order, ['recognition', 'wakeup'])

    def test_a_wakeup_check_yields_to_recognition_for_at_most_its_limit(self):
        lock = InferenceLock(wakeup_max_wait=0.05)
        stop, waited = threading.Event(), []

        def recognition_sample():            # one reservation across back-to-back model calls
            with lock.live_work():
                while not stop.is_set():
                    with lock('detect'):
                        time.sleep(0.01)

        def wakeup():
            started = time.monotonic()
            with lock.wakeup_work(), lock('detect'):
                waited.append(time.monotonic() - started)
        with ThreadPoolExecutor(2) as pool:
            sample = pool.submit(recognition_sample)
            wait_for(lambda: lock._live_reservations == 1)
            pool.submit(wakeup).result(timeout=2)
            stop.set()
            sample.result(timeout=2)
        self.assertGreaterEqual(waited[0], 0.045)   # recognition went first
        self.assertLess(waited[0], 0.5)             # but not for long

    def test_recognition_from_several_cameras_is_served_in_arrival_order(self):
        lock = InferenceLock()
        held, release, order = threading.Event(), threading.Event(), []

        def sample(camera):
            with camera_tag(camera), lock('detect'):
                order.append(camera)
        with ThreadPoolExecutor(4) as pool:
            first = pool.submit(self.hold, lock, held, release)
            self.assertTrue(held.wait(1))
            futures = []
            for n, camera in enumerate(('A', 'B', 'C'), start=1):
                futures.append(pool.submit(sample, camera))
                wait_for(lambda n=n: len(lock._queue) == n)
            release.set()
            for future in [first, *futures]:
                future.result(timeout=3)
        self.assertEqual(order, ['A', 'B', 'C'])

    def test_shadow_runs_last_and_is_skipped_when_the_engine_stays_busy(self):
        lock = InferenceLock()
        held, release = threading.Event(), threading.Event()
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.hold, lock, held, release)
            self.assertTrue(held.wait(1))
            started = time.monotonic()
            with camera_tag('front'), self.assertRaises(TimeoutError):
                with lock.wakeup_work(shadow=True), lock('detect'):
                    pass
            self.assertLess(time.monotonic() - started, 1.0)
            release.set()
            first.result(timeout=3)
        self.assertEqual(lock.report()['cameras']['front']['shadow']['skipped'], 1)
        self.assertEqual(lock._queue, {})

        held, release, order = threading.Event(), threading.Event(), []

        def shadow():
            with lock.wakeup_work(shadow=True), lock('detect'):
                order.append('shadow')

        def background():
            with lock.background_work(), lock('detect'):
                order.append('background')
        with patch.object(engine_module, 'SHADOW_MAX_WAIT', 5), ThreadPoolExecutor(3) as pool:
            first = pool.submit(self.hold, lock, held, release)
            self.assertTrue(held.wait(1))
            last = pool.submit(shadow)
            wait_for(lambda: len(lock._queue) == 1)
            middle = pool.submit(background)
            wait_for(lambda: len(lock._queue) == 2)
            release.set()
            for future in (first, last, middle):
                future.result(timeout=3)
        self.assertEqual(order, ['background', 'shadow'])

    def test_statistics_name_what_a_call_waited_behind(self):
        lock = InferenceLock(wakeup_max_wait=5)
        held, release, blocker = threading.Event(), threading.Event(), []

        def check():                          # camera 2's wake-up check holds the engine
            with camera_tag('2'), lock.wakeup_work(), lock('detect'):
                held.set()
                release.wait(3)

        def sample():
            with camera_tag('Enterance'), lock('detect'):
                blocker.append(lock.top_blocker())
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(check)
            self.assertTrue(held.wait(1))
            second = pool.submit(sample)
            wait_for(lambda: len(lock._queue) == 1)
            time.sleep(0.05)
            release.set()
            first.result(timeout=3)
            second.result(timeout=3)
        self.assertEqual(blocker, ['wakeup'])
        cameras = lock.report()['cameras']
        self.assertEqual(cameras['2']['wakeup']['calls'], 1)
        row = cameras['Enterance']['recognition']
        self.assertEqual(row['calls'], 1)
        self.assertGreaterEqual(row['wait_p50_ms'], 40)
        self.assertGreaterEqual(row['blocked_by_ms']['wakeup@2'], 40)

    def test_engine_health_and_anchor_calls_are_named(self):
        engine = FaceEngine.__new__(FaceEngine)
        engine._lock = InferenceLock()
        with camera_tag('Enterance'), engine.operation('anchor'), engine._lock('faces'):
            pass
        self.assertEqual(engine._lock.report()['cameras']['Enterance']['recognition']['calls'], 1)
        held, release, blocker = threading.Event(), threading.Event(), []

        def anchor():
            with camera_tag('Enterance'), engine.operation('anchor'), engine._lock('faces'):
                held.set()
                release.wait(3)

        def sample():
            with engine._lock('embed'):
                blocker.append(engine._lock.top_blocker())
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(anchor)
            self.assertTrue(held.wait(1))
            second = pool.submit(sample)
            wait_for(lambda: len(engine._lock._queue) == 1)
            time.sleep(.3)      # longer than a busy computer needs to wake the waiting thread
            release.set()
            first.result(timeout=3)
            second.result(timeout=3)
        self.assertEqual(blocker, ['anchor'])


class LivenessQueueTest(unittest.TestCase):
    CPU = SimpleNamespace(providers=lambda: ['CPUExecutionProvider'])

    def engine(self, native_device):
        engine = FaceEngine.__new__(FaceEngine)
        engine._lock, engine._liveness_lock = InferenceLock(), threading.Lock()
        engine.native_device = native_device
        return engine

    def test_liveness_reports_the_providers_it_actually_runs_on(self):
        detector = LivenessDetector(model_path='/missing/liveness.onnx')
        self.assertIsNone(detector.providers())
        detector._session = SimpleNamespace(get_providers=lambda: ['CPUExecutionProvider'])
        self.assertEqual(detector.providers(), ['CPUExecutionProvider'])


class WatcherQueueTest(unittest.TestCase):
    IMAGE = np.zeros((4, 4, 3), np.uint8)


class ShadowTimeLimitTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'p.json'
        self.profiles = CameraProfiles(self.path)
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True)

    def stored(self, camera='front'):
        return json.loads(self.path.read_text(encoding='utf-8'))[camera]

    def test_shadow_runs_for_one_or_twenty_four_hours(self):
        now = time.time()
        one = self.profiles.set_wakeup('front', native_shadow=True)
        self.assertEqual((one['native_shadow'], one['native_shadow_hours']), (True, 1))
        self.assertAlmostEqual(one['native_shadow_until'], now + 3600, delta=30)
        day = self.profiles.set_wakeup('front', native_shadow=True, shadow_hours=24)
        self.assertAlmostEqual(day['native_shadow_until'], now + 86400, delta=30)
        for bad in (2, '24', 0, True):
            with self.assertRaises(ValueError):
                self.profiles.set_wakeup('front', native_shadow=True, shadow_hours=bad)
        self.assertFalse(self.profiles.set_wakeup('front', event_source='frigate', native_shadow=False)['native_shadow'])
        self.assertFalse(any(key in self.stored() for key in SHADOW_KEYS))
        self.profiles.set_wakeup('front', native_shadow=True)
        native = self.profiles.set_wakeup('front', event_source='native')
        self.assertEqual((native['event_source'], native['native_shadow']), ('native', False))
        self.assertFalse(any(key in self.stored() for key in SHADOW_KEYS))

    def test_time_over_or_set_before_6121_counts_as_off(self):
        now = 1_000_000.0
        active = {'native_shadow': True, 'native_shadow_until': now + 60, 'native_shadow_hours': 1}
        self.assertEqual(shadow_until(active, now), now + 60)
        self.assertIsNone(shadow_until({**active, 'native_shadow_until': now - 1}, now))      # time over
        self.assertIsNone(shadow_until({'native_shadow': True}, now))                         # before 6.12.1
        self.assertIsNone(shadow_until({**active, 'native_shadow_until': now + 7300}, now))   # clock moved back
        self.assertIsNone(shadow_until({**active, 'event_source': 'native'}, now))            # FaceID wakes
        self.assertFalse(native_settings({**active, 'native_shadow_until': now - 1}, now)['native_shadow'])

    def test_the_end_time_survives_a_restart(self):
        self.profiles.set_wakeup('front', native_shadow=True, shadow_hours=24)
        restarted = CameraProfiles(self.path)
        self.assertTrue(restarted.get('front')['native_shadow'])
        self.assertEqual(restarted.expire_shadows(), [])
        self.assertEqual(restarted.expire_shadows(now=time.time() + 86400 + 120), ['front'])
        self.assertFalse(CameraProfiles(self.path).get('front')['native_shadow'])

    def test_expiry_removes_only_shadow_keys_and_waits_for_a_running_session(self):
        self.profiles.set_wakeup('front', native_shadow=True)
        self.profiles.add_direct_camera('nvr_ch1', URL)          # FaceID wake-up: never touched
        nvr = self.stored('nvr_ch1')
        later = time.time() + 3700
        self.assertEqual(self.profiles.expire_shadows(now=later, busy={'front'}), [])
        self.assertTrue(self.stored()['native_shadow'])         # keys stay while a session runs...
        self.assertFalse(native_settings(self.stored(), later)['native_shadow'])   # ...but it is already off
        self.assertEqual(self.profiles.expire_shadows(now=later), ['front'])
        stored = self.stored()
        self.assertFalse(any(key in stored for key in SHADOW_KEYS))
        self.assertEqual((stored['observation_source'], stored['min_face_px']), ('frigate_restream', 40))
        self.assertEqual(self.stored('nvr_ch1'), nvr)
        written = self.path.stat().st_mtime_ns
        self.assertEqual(self.profiles.expire_shadows(now=later), [])                     # nothing left: no write
        self.assertEqual(self.path.stat().st_mtime_ns, written)

    def test_a_shadow_set_before_6121_is_turned_off(self):
        data = json.loads(self.path.read_text(encoding='utf-8'))
        data['front']['native_shadow'] = True                    # 6.10.0-6.12.0 format: no end time
        self.path.write_text(json.dumps(data), encoding='utf-8')
        self.assertFalse(self.profiles.get('front')['native_shadow'])
        self.assertEqual(self.profiles.expire_shadows(), ['front'])
        self.assertNotIn('native_shadow', self.stored())

    def test_expiry_stops_only_the_shadow_watcher_and_its_own_reader(self):
        processor = SimpleNamespace(camera_profiles=self.profiles,
                                    frigate=SimpleNamespace(_live_url=lambda camera: f'rtsp://127.0.0.1:8554/{camera}'))
        pool = SimpleNamespace(acquire_observation=Mock(), release_observation=Mock())
        observations = SimpleNamespace(lock=threading.RLock(), sessions={})
        source = NativeSource(observations, processor, pool=pool)
        self.profiles.set_wakeup('front', native_shadow=True)
        self.profiles.add_direct_camera('nvr_ch1', URL)
        source.sync()
        self.assertEqual(sorted(source.watchers), ['front', 'nvr_ch1'])
        observations.sessions = {'e1': {'camera': 'front'}}
        with patch('app.camera_profiles.time.time', return_value=time.time() + 3700):
            self.assertEqual(source.expire_shadows(), [])       # a session runs on front: keys stay
            source.sync()                                       # shadow counts as off: its watcher stops
            self.assertEqual(sorted(source.watchers), ['nvr_ch1'])
            pool.release_observation.assert_called_once_with('front')   # only the shadow watcher's reader
            observations.sessions = {}
            self.assertEqual(source.expire_shadows(), ['front'])
        self.assertEqual(self.profiles.get('nvr_ch1')['event_source'], 'native')

    def test_upgrade_turns_a_pre_6121_shadow_off_before_the_effective_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = startup_tests.UpgradeParityTests().make_687_install(root)
            profiles = json.loads((data / 'camera_profiles.json').read_text(encoding='utf-8'))
            profiles['Enterance']['native_shadow'] = True
            (data / 'camera_profiles.json').write_text(json.dumps(profiles), encoding='utf-8')
            effective, _, _, _ = startup_tests.start(root)
            self.assertNotIn('wakeup', effective['cameras']['Enterance'])
            stored = json.loads((data / 'camera_profiles.json').read_text(encoding='utf-8'))['Enterance']
            self.assertNotIn('native_shadow', stored)
            self.assertEqual(stored['observation_source'], 'frigate_restream')


class NotesAndReportsTest(unittest.TestCase):

    def test_readers_report_the_decoder_in_use(self):
        def popen(*args, **kwargs):
            return SimpleNamespace(stderr=SimpleNamespace(readline=lambda: b''), stdout=None)
        self.assertEqual(decoder_kind(VaapiCapture('rtsp://x', device='/dev/dri/renderD128', popen=popen)), 'vaapi')
        self.assertEqual(decoder_kind(VaapiCapture('rtsp://x', device=None, popen=popen)), 'ffmpeg_cpu')
        self.assertEqual(decoder_kind(object()), 'opencv_cpu')
        self.assertIsNone(decoder_kind(None))
        self.assertIn('decoder', READER_SAMPLE)

    def test_capture_keeps_scheduler_numbers_and_safe_labels_only(self):
        snapshot = _scheduler_snapshot({'wakeup_max_wait_ms': 300, 'shadow_max_wait_ms': 150, 'cameras': {
            'Enterance': {'recognition': {'calls': 3, 'wait_p50_ms': 12.0, 'secret': 'x',
                                          'blocked_by_ms': {'wakeup@2': 90.0, 'anchor@Enterance': 40.0, 'bad label': 1}},
                          'bogus': {'calls': 1}},
            'bad/camera': {'recognition': {'calls': 1}}}})
        self.assertEqual((snapshot['wakeup_max_wait_ms'], list(snapshot['cameras'])), (300, ['Enterance']))
        self.assertEqual(snapshot['cameras']['Enterance'], {'recognition': {
            'calls': 3, 'wait_p50_ms': 12.0, 'blocked_by_ms': {'wakeup@2': 90.0, 'anchor@Enterance': 40.0}}})


if __name__ == '__main__':
    unittest.main()
