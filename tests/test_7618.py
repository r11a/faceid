"""7.6.18: which Frigate stream may act as a door camera, damaged permissions, and a refused list after
a restart. Beside Codex's own cases of 20 Dec 2026 in test_7618_codex.py."""
import json
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import requests

import test_7616 as suite
import test_7617 as fixes
from app import setup_wizard
from app.camera_profiles import DOOR_KEY, DoorStream
from app.frigate_api import FrigateAPI
from app.native_source import NativeSource


class StreamTests(suite.Exchange):
    """The camera reads a Frigate restream; `frigate` is the real client with a made-up catalogue."""

    def setUp(self):
        super().setUp()
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True, liveness_mode='required')
        self.frigate = self.processor.frigate = FrigateAPI('https://frigate.invalid')
        self.profiles.door_frigate = lambda: 'frigate.invalid'
        self.frigate.restream_overrides = self.profiles.restream_map()
        self.frigate.request = Mock(side_effect=self.reply)
        self.offer('front_main', 'front_main', 'other_view')
        self.source = NativeSource(Mock(), self.processor, pool=Mock())

    def reply(self, *args, **kwargs):
        if self.catalogue is None:
            raise requests.ConnectionError('down')
        return Mock(status_code=200, json=Mock(return_value=self.catalogue))

    def offer(self, live, *streams):
        """Frigate names `live` for the camera and has these restreams; nothing: it is out of reach."""
        self.catalogue = {'cameras': {'front': {'live': {'streams': {'Main': live}}}},
                          'go2rtc': {'streams': {name: [] for name in streams}}} if live else None
        self.frigate._stream_config_until = 0

    def stream(self):
        url = self.frigate.live_url('front')
        return url and url.rsplit('/', 1)[-1]

    def pick(self, alias):
        setup_wizard.apply_setup(self.root, self.profiles, {'streams': {'front': alias}})
        self.c.grants_changed()

    def test_the_stream_at_the_switch_is_the_only_one_ever_read(self):
        self.assertEqual(self.stream(), 'front_main')
        self.assigned()
        binding = self.c.assignment('front')
        self.offer('other_view', 'front_main', 'other_view')            # Frigate's own choice moves
        self.assertEqual((self.stream(), self.state()), ('front_main', 'assigned'))
        self.offer('other_view', 'other_view')                          # the approved one is gone
        self.assertEqual((self.stream(), self.state()), (None, ('blocked', 'camera_stream_missing')))
        for use in (self.source.wanted, self.frigate.main_stream_frame_bytes.__get__(self.frigate)):
            self.assertFalse(use('front') if use != self.source.wanted else use())
        self.offer('other_view', 'front_main', 'other_view')            # and back
        self.assertEqual((self.stream(), self.state(), self.c.assignment('front')), ('front_main', 'assigned', binding))

    def test_an_outage_of_frigate_takes_no_reader_away(self):
        for alias in (None, 'front_main'):
            with self.subTest(alias=alias):
                self.setUp(); self.pick(alias); self.assigned()
                self.offer(None)
                self.assertIsNone(self.stream())
                self.assertTrue(self.c._report_security_once())
                self.assertEqual((self.state(), list(self.a.assigned)), ('assigned', [self.front]))
                self.offer('front_main', 'front_main')
                self.assertEqual(self.stream(), 'front_main')

    def test_a_chosen_stream_that_is_gone_is_not_replaced(self):
        self.pick('front_main')
        self.offer('other_view', 'other_view')
        self.assertEqual(self.stream(), 'other_view')                   # no door camera: as before
        self.assigned()
        self.assertEqual((self.stream(), self.state()), (None, ('blocked', 'camera_stream_missing')))
        self.pick('other_view')                                         # the administrator's decision
        self.assertEqual((self.stream(), self.c.door_names), ('other_view', frozenset()))
        self.c._report_security_once()
        self.assertEqual(self.a.assigned, {})

    def test_without_an_answer_the_camera_waits_for_its_stream(self):
        self.offer(None)
        self.assigned()
        self.assertEqual((self.stream(), self.state()), (None, ('blocked', 'camera_stream_missing')))
        self.offer('front_main', 'front_main', 'other_view')
        self.assertIsNone(self.stream())                                # recognition never decides it
        granted = self.profiles.door_grants()
        self.assertEqual(list(self.source.wanted()), [])                # Frigate wakes this camera
        self.assertEqual((self.stream(), self.state(), self.profiles.door_grants()), ('front_main', 'assigned', granted))
        self.offer('other_view', 'front_main', 'other_view')
        self.source.wanted()
        self.assertEqual(self.stream(), 'front_main')

    def test_a_switch_changed_while_frigate_is_asked_keeps_its_own_decision(self):
        self.offer(None); self.c.door_use('front', True); self.offer('front_main', 'front_main')
        ask = self.frigate.default_stream

        def off(camera):
            self.profiles.set_door_use('front', False)
            return ask(camera)
        self.frigate.default_stream = off
        self.profiles.confirm_door_streams(self.frigate)
        self.assertEqual(self.profiles.door_grants(), {})

    def test_the_approved_stream_also_holds_after_a_restart(self):
        self.assigned()
        self.offer('other_view', 'front_main', 'other_view')
        self.frigate.restream_overrides = {}
        self.restarted()
        self.assertEqual(self.stream(), 'front_main')
        self.assertIsInstance(self.frigate.restream_overrides['front'], DoorStream)

    def test_switched_off_the_camera_follows_frigate_again(self):
        self.assigned()
        self.offer('other_view', 'front_main', 'other_view')
        self.c.door_use('front', False)
        self.assertEqual(self.stream(), 'other_view')
        self.c.door_use('front', True)
        self.assertEqual((self.stream(), self.state()), ('other_view', 'waiting_sync'))

    def test_another_kind_of_source_or_another_frigate_needs_a_new_approval(self):
        self.assigned()
        self.profiles.door_frigate = lambda: 'other.invalid'
        self.c.grants_changed()
        self.assertEqual((self.c.door_names, self.state()), (frozenset(), ('blocked', 'camera_changed')))
        self.profiles.door_frigate = lambda: 'frigate.invalid'
        self.c.grants_changed()
        self.assertTrue(self.c.door_camera('front'))
        for source in ('snapshots', 'frigate_restream'):
            self.profiles.update('front', min_face_px=40, role='entry', observation_source=source)
            self.assertEqual(self.profiles.door_grants(), {})


class DamageTests(suite.Exchange):
    def damage(self, **fields):
        data = json.loads(self.profiles.path.read_text())
        for name, value in fields.items():
            (data['front'] if name in ('observation_source', 'restream_alias', 'direct_rtsp_url') else data['front'][DOOR_KEY])[name] = value
        self.profiles.path.write_text(json.dumps(data))

    def test_every_malformed_field_blocks_and_names_the_camera(self):
        self.profiles.add_direct_camera('yard', 'rtsp://192.168.1.5/ch1')
        self.assigned()
        good, assigned = self.profiles.path.read_text(), dict(self.a.assigned)
        for fields in ({'activation_id': 'x'}, {'activation_id': str(uuid4()).upper()}, {'activation_id': 7}, {'pairing': 'ab'},
                       {'pairing': None}, {'source': 'http://x'}, {'source': 'rtsp:12'}, {'source': []}, {'stream': ''},
                       {'stream': '../x'}, {'frigate': 5}, {'observation_source': ''}, {'observation_source': None},
                       {'restream_alias': 'a/b'}, {'observation_source': 'direct_rtsp', 'direct_rtsp_url': 5}):
            with self.subTest(fields=fields):
                self.profiles.path.write_text(good)
                self.assertTrue(self.c._report_security_once())
                self.damage(**fields)
                sent = len(self.a.pools)
                self.profiles.set_enabled('yard', False)            # another camera's save hides nothing
                self.assertFalse(self.c._report_security_once())
                self.assertEqual((len(self.a.pools), self.a.assigned), (sent, assigned))
                self.assertEqual((self.c.not_ready(), self.c.status()['damaged_profile']), ('camera_settings_unreadable', 'front'))
                self.assertFalse(self.c.door_camera('front'))
        self.c.door_use('front', False)                             # the administrator's way out
        self.assertTrue(self.c._report_security_once())
        self.assertEqual((self.a.assigned, self.c.not_ready()), ({}, None))

    def test_valid_permissions_are_no_damage(self):
        self.assigned()
        self.damage(pairing='0' * 64)                               # of an earlier pairing
        self.assertTrue(self.c._report_security_once())
        self.assertEqual((self.a.assigned, self.state()), ({}, ('blocked', 'camera_changed')))
        self.damage(source='frigate:earlier')
        self.profiles.set_enabled('front', True)                    # ended
        self.assertTrue(self.c._report_security_once())


class ConflictTests(suite.Exchange):
    outdated = fixes.OutdatedPoolTests.outdated

    def saved(self):
        return json.loads((self.root / 'access1.json').read_text()).get('door_conflict')

    def later(self, connector):
        with patch('app.access1.time.time', return_value=time.time() + 3600):
            return connector._report_security_once()

    def test_every_restart_keeps_the_newer_list_until_the_administrator_decides(self):
        self.outdated(1_000_000)
        held = self.a.revision
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='direct_rtsp',
                             direct_rtsp_url='rtsp://192.168.1.9/ch1')
        for _ in range(3):
            peer = self.restarted()
            self.assertEqual(peer.not_ready(), 'door_pool_outdated')    # already before the first answer
            self.assertFalse(self.later(peer))
        self.assertEqual(self.a.grants, {'somebody': 'newer'})
        peer.door_use('front', True)
        peer = self.restarted()                                         # the decision is kept too
        self.assertTrue(peer._report_security_once())
        self.assertEqual((list(self.a.grants), peer.not_ready(), self.saved()), ([self.front], None, None))
        self.assertGreater(self.a.revision, held)

    def test_a_refusal_on_its_way_does_not_undo_the_decision(self):
        self.outdated(10)
        report = self.a.report_security

        def decided(*args):
            self.a.report_security = report
            self.c.door_use('front', False)
            return report(*args)
        self.a.report_security = decided
        self.assertFalse(self.c._report_security_once())
        self.assertTrue(self.saved()['approved'])
        self.assertTrue(self.c._report_security_once())
        self.assertEqual(self.a.grants, {})

    def test_a_refusal_of_the_decided_list_needs_a_new_decision(self):
        self.outdated(10)
        self.c.door_use('front', False)
        self.a.revision = int(time.time()) + 5000                       # newer again meanwhile
        self.assertFalse(self.c._report_security_once())
        self.assertEqual((self.saved()['approved'], self.saved()['revision']), (False, self.a.revision))

    def test_another_pairing_is_not_held_back(self):
        self.outdated(10)
        self.c.options = {**self.c.options, 'access1_token': 'acs_face_' + 'y' * 40}
        peer = suite.Access1()
        self.c.connect(peer)
        self.assertIsNone(self.c.sync_block)
        self.c.door_use('front', True)
        self.assertTrue(self.c._report_security_once())
        self.assertEqual(list(peer.grants), [self.front])

    def test_an_accepted_list_settles_it(self):
        self.outdated(10)
        self.a.revision = 0                                             # Access1 itself was restored
        self.assertTrue(self.restarted()._report_security_once())
        self.assertIsNone(self.saved())


if __name__ == '__main__':
    unittest.main()
