"""Native latency begins at local session creation and ends at confirmation."""
import unittest

from app.mqtt_listener import STREAM_SOURCE
import test_6100 as native


class NativeLatencyTests(unittest.TestCase):
    _base = native.NativePipelineTest
    setUp, face, frame = _base.setUp, _base.face, _base.frame
    use_native, native_sighting = _base.use_native, _base.native_sighting

    def test_confirmation_without_mqtt_preserves_access_submission(self):
        self.use_native()
        self.m.online = False
        state = self.native_sighting()['st']
        self.frame(1)
        self.assertEqual(self.p.performance()['native_live_to_recognition'], {})
        self.frame(2)
        elapsed = round((state['confirmed_monotonic'] - state['mqtt_received_monotonic']) * 1000, 2)
        self.frame(3)
        report = self.p.performance()
        self.assertEqual(report['native_live_to_recognition'], {
            'front': {'samples': 1, 'p50_ms': elapsed, 'p95_ms': elapsed}})
        self.assertNotIn('mqtt_to_recognition', report)
        self.assertEqual(self.integration._queue.qsize(), 1)

    def test_archived_and_invalid_samples_do_not_enter_native_statistics(self):
        state = dict(native_event=True, camera='front', mqtt_received_monotonic=4, confirmed_monotonic=5)
        record = self.p._record_recognition_timing
        record('ended', state, STREAM_SOURCE, False)
        record('archive', state, 'archive_event_crop', True)
        record('clip', state, 'clip', True)
        for start in (None, float('nan'), 6):
            record('invalid', dict(state, mqtt_received_monotonic=start), STREAM_SOURCE, True)
        record('mqtt', dict(state, native_event=False), 'snapshot', True)
        report = self.p.performance()
        self.assertEqual(report['native_live_to_recognition'], {})
        self.assertEqual(report['mqtt_to_recognition']['samples'], 1)

    def test_rolling_windows_are_per_camera_and_bounded(self):
        def sample(camera, seconds):
            state = dict(native_event=True, camera=camera, mqtt_received_monotonic=0, confirmed_monotonic=seconds)
            self.p._record_recognition_timing('event', state, STREAM_SOURCE, True)

        sample('retired', 10)
        sample('lobby', .5)
        sample('side', .25)
        for n in range(129):
            sample('front', n / 1000)
        self.assertEqual(self.p.performance()['native_live_to_recognition'], {
            'lobby': {'samples': 1, 'p50_ms': 500, 'p95_ms': 500},
            'side': {'samples': 1, 'p50_ms': 250, 'p95_ms': 250},
            'front': {'samples': 128, 'p50_ms': 64.5, 'p95_ms': 122}})
