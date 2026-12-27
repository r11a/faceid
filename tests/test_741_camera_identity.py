import json
import unittest
import test_access1 as baseline

class CameraIdentityTests(unittest.TestCase):
    setUp = baseline.Access1Tests.setUp
    _open_integration = baseline.Access1Tests._open_integration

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


class DuplicateClaimHistoryTests(unittest.TestCase):
    def test_late_access_proof_duplicate_is_also_recorded_in_history(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from app.mqtt_listener import EventProcessor, STREAM_SOURCE
        audit = Mock()
        connector = Mock()
        native = SimpleNamespace(visit=lambda *args: 'first', claim=lambda *args: False)
        processor = SimpleNamespace(setup_walk_test=None, access1=connector, audit=audit,
                                    stream_observations=SimpleNamespace(native=native))
        # 7.6.12: through the history queue (written in place here, as without audit_async)
        processor._audit_later = lambda write, *a, _key=None, _final=False, **k: EventProcessor._audit_later(
            processor, write, *a, _key=_key, _final=_final, **k)
        state = {"camera": "front", "native_event": True, "stream_observation": True, "attempts": 3}
        decision = SimpleNamespace(slug="alice", person="Alice", score=.9)
        self.assertIsNone(EventProcessor._submit_access1(processor, "again", state, decision, STREAM_SOURCE, lambda: True))
        connector.enqueue.assert_not_called()
        self.assertTrue(state["same_person_at_door"])
        audit.observation.assert_called_once_with("again", 3, "same_person_at_door", score=.9, source=STREAM_SOURCE)
