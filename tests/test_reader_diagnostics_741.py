import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.live_frames import LiveFrameReader, VaapiCapture, decoder_kind
from app.recognition_capture import RecognitionCapture, _engine_snapshot, _safe_fields


class ReaderDiagnosticsTests(unittest.TestCase):
    def test_follow_is_bounded_and_strict_default_remains(self):
        self.assertTrue(LiveFrameReader('fixture').strict_lag)
        for drift, accepted in ((.012, True), (.1, False)):
            reader = LiveFrameReader('fixture')
            reader.strict_lag = False
            for index in range(1, 3001):
                now = index * .04
                reader.note_read(.04)
                result = reader.accept_position(now * (1 - drift) * 1000, now, 0)
            self.assertEqual(result, accepted)
            self.assertLessEqual(reader.read_stats()['drift_ms_per_s'], 25.1)

    def test_gap_cannot_be_used_as_a_drift_budget(self):
        reader = LiveFrameReader('fixture')
        reader.strict_lag = False
        for now in (1., 2., 3.):
            reader.note_read(.04)
            reader.accept_position(now * 1000, now, 0)
        baseline = reader.clock_offset
        reader.note_read(.04)
        self.assertFalse(reader.accept_position(102000, 104, 0))
        self.assertEqual(reader.clock_offset, baseline)
        self.assertEqual(reader.clock_reason, 'buffering_growth')
        self.assertFalse(reader.accept_position(101000, 104.1, 0))
        self.assertEqual(reader.clock_reason, 'timestamp_nonprogressing')

    def test_generation_and_age_still_guard_cached_evidence(self):
        reader = LiveFrameReader('fixture')
        reader.state = 'streaming'
        record = {'arrived': 10., 'generation': 0}
        with patch('app.live_frames.time.monotonic', return_value=10.2):
            self.assertTrue(reader.record_is_current(record))
            reader.invalidate_clock('buffering_growth')
            self.assertFalse(reader.record_is_current(record))
        reader.generation = 0
        with patch('app.live_frames.time.monotonic', return_value=12.):
            self.assertFalse(reader.record_is_current(record))

    def test_actual_decoder_is_reported(self):
        capture = object.__new__(VaapiCapture)
        capture.device = None
        self.assertEqual(decoder_kind(capture), 'ffmpeg_cpu')
        capture.device = '/dev/dri/renderD128'
        self.assertEqual(decoder_kind(capture), 'vaapi')
        self.assertEqual(decoder_kind(object()), 'opencv_cpu')
        self.assertIsNone(decoder_kind(None))

    def test_capture_finds_watcher_when_frigate_has_no_reader(self):
        reader = SimpleNamespace(report=lambda: {'decoder': 'ffmpeg_cpu'})
        pool = SimpleNamespace(lock=threading.Lock(), readers={'front': reader})
        processor = SimpleNamespace(stream_observations=SimpleNamespace(native=SimpleNamespace(pool=pool)))
        capture = RecognitionCapture(processor)
        capture.run = {'camera': 'front'}
        self.assertEqual(capture._reader_state()['pool'], 'faceid_watcher')
        processor.frigate = SimpleNamespace(live_frames=SimpleNamespace(lock=threading.Lock(), readers={}))
        self.assertEqual(capture._reader_state()['decoder'], 'ffmpeg_cpu')
        processor.frigate.live_frames.readers['front'] = reader
        self.assertEqual(capture._reader_state()['pool'], 'frigate')

    def test_metadata_is_bounded_and_sanitized(self):
        raw = {'native_precision': 'f16', 'hardware': {'cpu_budget': 4,
            'openvino_devices': ['CPU', 'GPU.0', 'rtsp://PRIVATE'], 'fallback_reason': 'rtsp://PRIVATE'},
            'models': {'recognition': {'file': 'face.onnx', 'sha256': 'a' * 64},
                       'detection': {'file': '../PRIVATE.onnx', 'sha256': 'PRIVATE'}},
            'scheduler': {'cameras': {'front': {'recognition': {'calls': 4, 'wait_p95_ms': float('nan'),
                'blocked_by_ms': {'anchor@front': 5, 'rtsp://PRIVATE': 7, '../PRIVATE@front': 3}}},
                'rtsp://PRIVATE': {'recognition': {'calls': 3}}}}}
        result = _engine_snapshot(SimpleNamespace(health=lambda: raw))
        self.assertNotIn('PRIVATE', json.dumps(result, allow_nan=False))
        self.assertEqual(result['models']['recognition']['file'], 'face.onnx')
        self.assertEqual(result['hardware']['openvino_devices'], ['CPU', 'GPU.0'])
        self.assertEqual(result['scheduler']['cameras']['front']['recognition'],
                         {'calls': 4, 'blocked_by_ms': {'anchor@front': 5}})
        raw['scheduler']['cameras'] = ['bad shape']
        raw['hardware']['openvino_devices'] = {'bad': 'shape'}
        self.assertEqual(_engine_snapshot(SimpleNamespace(health=lambda: raw))['scheduler']['cameras'], {})
        self.assertEqual(_safe_fields({'native_precision': 'f16', 'new_visit': True,
                                      'detection_blocked_by': 'anchor'}),
                         {'native_precision': 'f16', 'new_visit': True, 'detection_blocked_by': 'anchor'})
