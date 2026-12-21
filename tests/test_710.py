"""7.1.0: safety and reliability fixes taken from 7.0.2 (plus our camera-ownership rule).

The ported 7.0.2 tests live next to the code they cover (test_access1*, test_stream_observation,
test_snapshot_subject_association, test_live_consensus_bench). These cover the rest.
"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np

from app.camera_profiles import CameraProfiles
from app.liveness import MIN_PAD_FACE_PX, LivenessDetector
from app.setup_wizard import WalkTest, WalkTestConflict
from app.subject_association import ANCHOR_STRONG_MIN_FACE_PX, anchor_grade
import test_access1 as baseline


def detector_with_live_model():
    detector = LivenessDetector()
    detector._session = Mock()
    detector._session.get_inputs.return_value = [SimpleNamespace(name='input')]
    detector._session.run.return_value = [np.asarray([[5.0, -5.0]])]
    return detector


class LivenessInputTests(unittest.TestCase):
    def test_partly_visible_face_is_measured_by_its_visible_pixels(self):
        # Codex's reproduction: an 80 px box with only 40 px inside the picture.
        crop, size = LivenessDetector._crop(np.zeros((200, 200, 3), np.uint8), [-40, 10, 40, 90])
        self.assertIsNone(crop)
        self.assertEqual(size, 40)
        result = detector_with_live_model().analyze(np.zeros((200, 200, 3), np.uint8),
                                                    SimpleNamespace(bbox=[-40, 10, 40, 90]))
        self.assertEqual(result['state'], 'insufficient')
        self.assertIsNone(result['live'])

    def test_whole_face_inside_the_picture_is_still_checked(self):
        result = detector_with_live_model().analyze(np.zeros((200, 200, 3), np.uint8),
                                                    SimpleNamespace(bbox=[20, 20, 20 + MIN_PAD_FACE_PX, 20 + MIN_PAD_FACE_PX]))
        self.assertEqual(result['state'], 'live')

    def test_broken_boxes_fail_closed(self):
        for bbox in ([10, 10, 10, 80], [80, 10, 10, 90], [float('nan'), 0, 80, 80], [0, 0, float('inf'), 80]):
            with self.subTest(bbox=bbox):
                result = detector_with_live_model().analyze(np.zeros((200, 200, 3), np.uint8),
                                                            SimpleNamespace(bbox=bbox))
                self.assertEqual(result['state'], 'unavailable')
                self.assertIsNone(result['live'])

    def test_threshold_must_be_a_number_from_zero_to_one(self):
        for value in (-0.1, 1.1, float('nan'), float('inf')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                LivenessDetector(threshold=value)
        self.assertEqual(LivenessDetector(threshold=0.5).threshold, 0.5)


class AnchorGradeTests(unittest.TestCase):
    def test_small_reference_is_never_strong(self):
        details = {'anchor_sharpness': 0.9, 'anchor_frontal': 0.9, 'anchor_pitch': 0.0, 'anchor_quality': 0.8}
        self.assertFalse(anchor_grade({**details, 'anchor_face_px': ANCHOR_STRONG_MIN_FACE_PX - 1})[0])
        self.assertTrue(anchor_grade({**details, 'anchor_face_px': ANCHOR_STRONG_MIN_FACE_PX})[0])


class CameraIdentityTests(unittest.TestCase):
    setUp = baseline.Access1Tests.setUp

    def ids(self):
        return {entry['name']: entry['id'] for entry in self.integration.directory()['cameras']}

    def test_upgrade_keeps_existing_ids(self):
        # A 6.12.2 config has no recorded owners: the first 7.1.0 directory keeps every ID.
        self.processor.camera_profiles.direct_cameras.return_value = []
        self.integration.config.pop('direct_cameras', None)
        self.integration.config['cameras'] = {'front': 'front-id', 'nvr': 'nvr-id'}
        self.processor.camera_profiles.direct_cameras.return_value = ['nvr']
        self.assertEqual(self.ids(), {'front': 'front-id', 'nvr': 'nvr-id'})
        saved = json.loads(self.integration.path.read_text(encoding='utf-8'))
        self.assertEqual(saved['direct_cameras'], ['nvr'])

    def test_name_moving_between_faceid_only_and_frigate_gets_a_new_id(self):
        self.processor.camera_profiles.direct_cameras.return_value = ['nvr']
        first = self.ids()
        # The same name now comes from Frigate: another physical camera, so a new ID.
        self.response.json.return_value = {'cameras': {'front': {}, 'nvr': {}}}
        self.processor.camera_profiles.direct_cameras.return_value = []
        second = self.ids()
        self.assertEqual(second['front'], first['front'])
        self.assertNotEqual(second['nvr'], first['nvr'])
        # Steady state: no further change.
        self.assertEqual(self.ids(), second)

    def test_unreadable_profiles_keep_faceid_only_ids(self):
        self.processor.camera_profiles.direct_cameras.return_value = ['nvr']
        first = self.ids()
        self.processor.camera_profiles.direct_cameras.side_effect = OSError()
        self.assertNotIn('nvr', self.ids())
        self.processor.camera_profiles.direct_cameras.side_effect = None
        self.assertEqual(self.ids(), first)


class CameraProfilesReadableTests(unittest.TestCase):
    def test_require_readable_raises_on_a_broken_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'camera_profiles.json'
            profiles = CameraProfiles(path)
            path.write_text('{broken', encoding='utf-8')
            self.assertEqual(profiles.direct_cameras(), [])
            with self.assertRaises(OSError):
                profiles.direct_cameras(require_readable=True)


class WalkTestTests(unittest.TestCase):

    def test_conflict_is_http_409(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app import setup_api
        from app.access1_admin import require_setup_admin
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            profiles = CameraProfiles(root / 'camera_profiles.json')
            walk = WalkTest()
            processor = SimpleNamespace(frigate=SimpleNamespace(config=Mock(return_value={'cameras': {'front': {}}})),
                                        camera_profiles=profiles, setup_walk_test=walk)
            app = FastAPI()
            setup_api.register(app, {}, None, None, processor, root)
            app.dependency_overrides[require_setup_admin] = lambda: 'a' * 32
            client = TestClient(app)
            post = lambda: client.post('/api/setup/walk-test', json={'camera': 'front', 'seconds': 60},
                                       headers={'X-FaceID-Setup': '1'})
            self.assertEqual(post().status_code, 200)
            response = post()
            self.assertEqual(response.status_code, 409)
            self.assertIn('already running', response.json()['detail'])


class SmallFixTests(unittest.TestCase):
    def test_server_ignores_forwarded_client_addresses(self):
        source = (Path(__file__).resolve().parents[1] / 'app' / 'main.py').read_text(encoding='utf-8')
        self.assertIn('proxy_headers=False', source)

    def test_restored_photo_keeps_its_source(self):
        from app.gallery import Gallery
        with tempfile.TemporaryDirectory() as temp:
            gallery = Gallery(Path(temp))
            gallery.persons_dir.mkdir(parents=True, exist_ok=True)
            (gallery.persons_dir / 'alice').mkdir()
            (gallery.persons_dir / 'alice' / 'a.jpg').write_bytes(b'x')
            emb = np.ones((1, 512), np.float32) / np.sqrt(512)
            gallery._cache['alice'] = {'name': 'Alice', 'files': ['a.jpg'], 'emb': emb,
                                       'sources': {'a.jpg': {'event_id': 'e1', 'camera': 'front'}}}
            gallery._persist = Mock()
            gallery.set_aside_face('alice', 'a.jpg', '')
            entry = gallery._cache['alice']
            entry['files'] = []; entry['emb'] = np.zeros((0, 512), np.float32); entry['sources'] = {}
            self.assertTrue(gallery.restore_trimmed('alice', 'a.jpg'))
            self.assertEqual(entry['sources']['a.jpg'], {'event_id': 'e1', 'camera': 'front'})


if __name__ == '__main__':
    unittest.main()
