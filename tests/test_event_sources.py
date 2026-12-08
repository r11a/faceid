"""S3 event-source interface: Frigate events become Sightings; the stream observer reads
video and association inputs through the media provider. Behaviour is unchanged."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np

from app import event_sources
import test_stream_observation as stream_tests


class SightingTest(unittest.TestCase):
    def test_frigate_event_normalized(self):
        after = {'id': 'e1', 'camera': 'front', 'label': 'person', 'start_time': 10.0,
                 'box': [1, 2, 30, 40], 'frame_time': 11.0, 'end_time': None}
        self.assertEqual(event_sources.from_frigate(after, 'new', True), {
            'source': 'frigate', 'id': 'e1', 'camera': 'front', 'kind': 'new', 'label': 'person',
            'start_time': 10.0, 'ended': False, 'false_positive': False, 'retained': True,
            'box': {'box': [1.0, 2.0, 30.0, 40.0], 'frame_time': 11.0, 'space': 'detect'}})
        ended = event_sources.from_frigate({**after, 'end_time': 12.0, 'false_positive': True, 'box': [5, 5, 1, 1]}, 'end')
        self.assertEqual((ended['ended'], ended['false_positive'], ended['box']), (True, True, None))

    def test_camera_source_defaults_to_frigate(self):
        self.assertEqual(event_sources.camera_source({}), 'frigate')
        self.assertEqual(event_sources.camera_source(None), 'frigate')
        self.assertEqual(event_sources.camera_source({'event_source': 'unknown'}), 'frigate')

    def test_media_reads_the_current_frigate_client(self):
        processor = SimpleNamespace(frigate=None)
        media = event_sources.FrigateMedia(processor)
        first = SimpleNamespace(_live_url=lambda camera: 'rtsp://a/' + camera, detect_size=lambda camera: (640, 360),
                                live_frames=SimpleNamespace(acquire_observation=Mock(return_value='r'),
                                                            release_observation=Mock()))
        processor.frigate = first
        self.assertEqual((media.live_url('front'), media.detect_size('front'), media.acquire('front', 'u')),
                         ('rtsp://a/front', (640, 360), 'r'))
        media.release('front')
        first.live_frames.release_observation.assert_called_once_with('front')
        processor.frigate = SimpleNamespace()
        self.assertIsNone(media.detect_size('front'))


class StreamPathThroughInterfaceTest(unittest.TestCase):
    """The existing stream tests' setup (borrowed, not inherited), driven through the new entry points."""
    _base = stream_tests.StreamTests
    setUp, face, trigger = _base.setUp, _base.face, _base.trigger

    def test_frigate_mqtt_event_reaches_observer_as_a_sighting(self):
        seen = []
        original = self.m.sighting
        self.m.sighting = lambda sight: seen.append(sight) or original(sight)
        session = self.trigger(box=[0, 0, 50, 50], frame_time=time.time())
        self.assertEqual(seen[0]['source'], 'frigate')
        self.assertEqual(seen[0]['box']['space'], 'detect')
        self.assertEqual(session['frigate_box']['box'], [0.0, 0.0, 50.0, 50.0])
        self.frigate.live_frames.acquire_observation.assert_called_once_with('front', 'rtsp://frigate:8554/front')

    def test_sighting_from_another_source_is_not_taken_for_a_frigate_camera(self):
        self.m.sighting(event_sources.sighting(source='native', event_id='n1', camera='front', kind='new',
                                               start_time=time.time()))
        self.assertNotIn('n1', self.m.sessions)
        self.frigate.live_frames.acquire_observation.assert_not_called()

    def test_end_closes_the_session_and_releases_the_reader(self):
        self.trigger()
        self.trigger(kind='end', end_time=time.time())
        self.assertNotIn('event-1', self.m.sessions)
        self.frigate.live_frames.release_observation.assert_called_with('front')

    def test_stream_space_box_needs_no_detect_size(self):
        self.p.box_association = True
        face = SimpleNamespace(bbox=np.array([40, 40, 60, 60], np.float32))
        record = {'arrived': time.monotonic(), 'image': np.zeros((100, 200, 3), np.uint8)}
        now = time.time()
        inside = {'box': [30, 30, 70, 70], 'frame_time': now, 'space': 'stream'}
        outside = {'box': [120, 30, 190, 70], 'frame_time': now, 'space': 'stream'}
        self.assertTrue(self.m._inside_box('front', inside, record, face))
        self.assertFalse(self.m._inside_box('front', outside, record, face))
        # A detect-space box still needs Frigate's detect size (none here): no binding.
        self.assertFalse(self.m._inside_box('front', {**inside, 'space': 'detect'}, record, face))

    def test_media_without_anchors_reports_it(self):
        self.m.media.anchors = False
        session = self.trigger()
        session['anchor_fetch_started'] = time.perf_counter()
        image, reason, _ = self.m._prepare_anchor(session)
        self.assertEqual((image, reason), (None, 'anchor_not_supported'))


if __name__ == '__main__':
    unittest.main()
