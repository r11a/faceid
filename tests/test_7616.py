"""7.6.16: a camera asks for a door only when the administrator switched that on in FaceID and Access1
gave it a reader; the next person in the same place on a local-only camera; a calibration that never
recommends a wrong name. From the reviews of 7.6.15 by the second developer and by Codex (19 Dec 2026)."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import test_768 as minutes
import test_access1 as base
from app import setup_wizard
from app.access1 import Access1Integration
from app.access1_transport import DoorListError, MAX_DOORS, Transport
from app.calibration import UNKNOWN_LABEL, build_calibration_report
from app.camera_profiles import CameraProfiles, LocalOnlyCamera
from door_pool import PAIRED, Access1, wire


class PermissionTests(unittest.TestCase):
    """The switch itself, in the camera's profile."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'camera_profiles.json'
        self.profiles = CameraProfiles(self.path)
        self.pairing = '1' * 64
        self.profiles.door_pairing = lambda: self.pairing
        self.profiles.door_frigate = lambda: 'frigate.invalid'
        self.profiles.update('lobby', min_face_px=40, role='entry', liveness_mode='local_only')
        self.profiles.update('front', min_face_px=40, role='entry', liveness_mode='advisory')

    def mode(self, camera):
        return self.profiles.get(camera)['liveness_mode']

    def test_a_local_only_camera_stays_local_until_that_is_ended_explicitly(self):
        with self.assertRaises(LocalOnlyCamera):
            self.profiles.set_door_use('lobby', True)
        self.assertEqual((self.mode('lobby'), self.profiles.door_grants()), ('local_only', {}))
        self.profiles.set_door_use('lobby', True, end_local_only=True)
        self.assertEqual(self.mode('lobby'), 'required')
        self.profiles.set_door_use('lobby', False)
        self.assertEqual((self.mode('lobby'), self.profiles.door_grants()), ('local_only', {}))

    def test_switching_on_twice_keeps_the_activation_and_off_and_on_gives_a_new_one(self):
        self.profiles.set_door_use('front', True)
        first = self.profiles.door_grants()['front']
        self.profiles.set_door_use('front', True)
        for save in (lambda: self.profiles.update('front', min_face_px=60, role='exit', liveness_mode='off'),
                     lambda: self.profiles.set_role('front', 'entry'),
                     lambda: self.profiles.set_enabled('front', False),
                     lambda: self.profiles.set_keep_open('front', True)):
            save()
            self.assertEqual((self.profiles.door_grants()['front'], self.mode('front')), (first, 'required'))
        again = CameraProfiles(self.path)
        again.door_pairing = lambda: self.pairing
        again.door_frigate = self.profiles.door_frigate
        self.assertEqual(again.door_grants(), {'front': first})
        self.profiles.set_door_use('front', False)
        self.profiles.set_door_use('front', True)
        self.assertNotEqual(self.profiles.door_grants()['front'], first)

    def test_choosing_local_only_ends_the_permission(self):
        self.profiles.set_door_use('front', True)
        self.profiles.update('front', min_face_px=40, role='entry', liveness_mode='local_only')
        self.assertEqual((self.mode('front'), self.profiles.door_grants()), ('local_only', {}))

    def test_another_pairing_or_camera_address_does_not_inherit_it(self):
        self.profiles.add_direct_camera('nvr', 'rtsp://user:one@192.168.1.5/ch1')
        for camera in ('front', 'nvr'):
            self.profiles.set_door_use(camera, True)
        granted = self.profiles.door_grants()
        self.profiles.add_direct_camera('nvr', 'rtsp://user:two@192.168.1.5:554/ch1')     # only the password
        self.assertEqual(self.profiles.door_grants(), granted)
        self.profiles.add_direct_camera('nvr', 'rtsp://user:two@192.168.1.5/ch2')
        self.assertEqual(set(self.profiles.door_grants()), {'front'})
        self.assertTrue(self.profiles.get('nvr')['access1_door_lapsed'])
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='direct_rtsp',
                             direct_rtsp_url='rtsp://192.168.1.9/ch1')
        self.assertEqual(self.profiles.door_grants(), {})
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='snapshots')
        self.assertEqual(self.profiles.door_grants(), {})           # it is not given back with the old source
        self.profiles.set_door_use('front', True)
        self.pairing = '2' * 64
        self.assertEqual((self.profiles.door_grants(), self.mode('front')), ({}, 'advisory'))
        self.pairing = None
        with self.assertRaises(LookupError):
            self.profiles.set_door_use('lobby', True, end_local_only=True)
        self.profiles.set_door_use('front', False)                  # off works without a connection
        self.assertNotIn('access1_door_lapsed', self.profiles.get('front'))

    def test_a_removed_camera_that_comes_back_starts_without_it(self):
        self.profiles.add_direct_camera('nvr', 'rtsp://192.168.1.5/ch1')
        self.profiles.set_door_use('nvr', True)
        self.profiles.remove_direct_camera('nvr')
        self.profiles.add_direct_camera('nvr', 'rtsp://192.168.1.5/ch1')
        self.assertEqual(self.profiles.door_grants(), {})

    def test_unreadable_profiles_are_never_an_empty_list(self):
        self.profiles.set_door_use('front', True)
        for broken in (b'{', b'[]', b'\xff\xfe\x00'):
            self.path.write_bytes(broken)
            with self.assertRaises(OSError):
                self.profiles.door_grants()
            with self.assertRaises(OSError):
                self.profiles.set_door_use('front', False)
            self.assertEqual(self.path.read_bytes(), broken)

    def test_the_activation_is_never_listed(self):
        self.profiles.set_door_use('front', True)
        listed = json.dumps([self.profiles.all(), self.profiles.get('front')])
        self.assertNotIn(self.profiles.door_grants()['front'], listed)
        self.assertNotIn(self.pairing, listed)

    def test_the_64th_is_the_last(self):
        for number in range(MAX_DOORS):
            self.profiles.set_door_use(f'c{number}', True)
        with self.assertRaises(ValueError):
            self.profiles.set_door_use('front', True)

    def test_a_site_file_neither_gives_nor_takes_it(self):
        data = self.path.parent
        self.profiles.set_door_use('lobby', True, end_local_only=True)
        grants, stored = self.profiles.door_grants(), self.path.read_bytes()
        site = setup_wizard.export_site({}, data, self.profiles, '7.6.16')
        self.assertNotIn(grants['lobby'], json.dumps(site))
        names = {'lobby', 'front'}
        result = setup_wizard.import_site({}, data, self.profiles, site, names, apply=True)
        self.assertEqual((result['cameras'], self.path.read_bytes()), ({}, stored))      # nothing to change
        site['cameras']['lobby']['min_face_px'] = 80
        setup_wizard.import_site({}, data, self.profiles, site, names, apply=True)
        self.assertEqual(self.profiles.door_grants(), grants)
        self.profiles.set_door_use('lobby', False)
        self.assertEqual((self.mode('lobby'), self.profiles.get('lobby')['min_face_px']), ('local_only', 80))
        setup_wizard.import_site({}, data, self.profiles, site, names, apply=True)
        self.assertEqual(self.profiles.door_grants(), {})


class WireTests(unittest.TestCase):
    """The exchange as it is sent and read."""

    def setUp(self):
        with patch('app.access1_transport.ssl.create_default_context'):
            self.transport = Transport(*PAIRED.values(), None)
        patcher = patch('app.access1_transport.http.client.HTTPSConnection')
        self.connection = patcher.start().return_value; self.addCleanup(patcher.stop)
        self.response = self.connection.getresponse.return_value
        self.response.status = 200
        self.instance, self.camera, self.other = (str(uuid4()) for _ in range(3))
        self.pool = {'revision': 12, 'grants': [{'camera_id': self.camera, 'activation_id': str(uuid4())},
                                                {'camera_id': self.other, 'activation_id': str(uuid4())}]}
        self.good = {'instance_id': self.instance, 'status': 'status_received', 'door_pool_version': 1,
                     'door_pool_revision': 12, 'requests_enabled': True, 'sync_events': True,
                     'door_cameras': [self.camera], 'camera_bindings': {self.camera: 'binding-1'}}

    def ask(self, answer, pool=True):
        self.response.read.return_value = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return self.transport.report_security(self.instance, True, self.pool if pool else None)

    def test_an_older_access1_gets_exactly_the_old_question(self):
        value = self.ask({'instance_id': self.instance, 'status': 'status_received', 'door_cameras': ['x']}, pool=False)
        self.assertEqual((list(value), value.pool_version), ([], None))         # its assignments open nothing
        call = self.connection.request.call_args
        self.assertEqual(json.loads(call.kwargs['body']), {'instance_id': self.instance, 'secure': True, 'schema_version': 1})
        self.assertEqual(call.kwargs['headers']['X-FaceID-Sync'], '1')

    def test_the_agreed_exchange(self):
        value = self.ask(self.good)
        self.assertEqual((list(value), value.bindings, value.sync_events, value.requests_enabled),
                         ([self.camera], {self.camera: 'binding-1'}, True, True))
        body = json.loads(self.connection.request.call_args.kwargs['body'])
        self.assertEqual(body, {'schema_version': 1, 'instance_id': self.instance, 'secure': True, 'door_pool': self.pool})
        self.assertEqual(list(self.ask({**self.good, 'door_cameras': [], 'camera_bindings': {}})), [])

    def test_whatever_is_not_complete_is_refused_as_a_whole(self):
        stranger = str(uuid4())
        missing = [{key: value for key, value in self.good.items() if key != left_out} for left_out in self.good]
        wrong = [{**self.good, **change} for change in (
            {'instance_id': stranger}, {'status': 'ok'}, {'door_pool_version': 2}, {'door_pool_version': True},
            {'door_pool_revision': 11}, {'door_pool_revision': '12'}, {'requests_enabled': 1}, {'sync_events': None},
            {'door_cameras': None}, {'door_cameras': [1], 'camera_bindings': {}},
            {'door_cameras': [self.camera] * 2}, {'door_cameras': [stranger], 'camera_bindings': {stranger: 'b'}},
            {'camera_bindings': {}}, {'camera_bindings': []}, {'camera_bindings': {self.camera: ''}},
            {'camera_bindings': {self.camera: 'x' * 101}}, {'camera_bindings': {self.camera: 5}},
            {'camera_bindings': {self.camera: 'b', self.other: 'c'}})]
        for answer in (*missing, *wrong, b'', b'<html>', b'[]', b'\xff', b' ' * 20000):
            with self.subTest(answer=answer), self.assertRaises(DoorListError):
                self.ask(answer)

    def test_the_largest_exchange_fits_both_limits(self):
        self.pool = {'revision': 2 ** 40, 'grants': [
            {'camera_id': str(uuid4()), 'activation_id': str(uuid4())} for _ in range(MAX_DOORS)]}
        cameras = [item['camera_id'] for item in self.pool['grants']]
        answer = {**self.good, 'door_pool_revision': 2 ** 40, 'door_cameras': cameras,
                  'camera_bindings': {camera: 'x' * 100 for camera in cameras}}
        self.assertEqual(len(self.ask(answer)), MAX_DOORS)
        self.assertLess(len(self.connection.request.call_args.kwargs['body']), 8192)    # Access1's proxy today
        self.assertLess(len(json.dumps(answer)), 16384)


class Exchange(unittest.TestCase):
    event = base.Access1Tests.event

    def setUp(self):
        base.Access1Tests.setUp(self)
        self.c, self.a = self.integration, Access1()
        self.processor.liveness.enabled = True
        self.profiles = CameraProfiles(self.root / 'camera_profiles.json')
        self.profiles.door_frigate = lambda: 'frigate.invalid'     # as main does; without it no Frigate camera gets a door
        self.profiles.update('front', min_face_px=40, role='entry', liveness_mode='advisory')
        self.c.directory()
        self.front = self.c.config['cameras']['front']
        wire(self.c, self.profiles, self.a)

    def state(self):
        value = self.c.door_states().get('front', {'state': 'off', 'reason': None})
        return value['state'] if value['reason'] is None else (value['state'], value['reason'])

    def on(self):
        self.c.door_use('front', True)
        self.assertTrue(self.c._report_security_once())

    def assigned(self):
        self.on(); self.a.assign(self.front)
        self.assertTrue(self.c._report_security_once())
        self.assertTrue(self.c.door_camera('front'))

    def restarted(self, access1=None):
        again = Access1Integration(self.root, self.audit, gallery=self.gallery, processor=self.processor, options=dict(PAIRED))
        self.addCleanup(again.journal._con.close)
        wire(again, self.profiles, access1 or self.a)
        return again


class ExchangeTests(Exchange):
    def test_from_the_switch_to_the_door(self):
        self.assertTrue(self.c._report_security_once())
        self.assertEqual((self.a.pools[-1]['grants'], self.state()), ([], 'off'))
        self.c._security_changed.clear()
        self.c.door_use('front', True)
        self.assertTrue(self.c._security_changed.is_set())                  # Access1 hears it at once
        self.assertEqual((self.state(), self.c.door_camera('front')), ('waiting_sync', False))
        self.c._report_security_once()
        self.assertEqual((self.state(), self.c.door_camera('front')), ('waiting_assignment', False))
        self.assertEqual(self.c.present(self.event())['reason'], 'camera_not_on_a_door')
        self.a.assign(self.front)
        self.c._report_security_once()
        self.assertEqual((self.state(), self.c.present(self.event())['state']), ('assigned', 'accepted'))
        self.assertEqual(self.a.calls[0]['camera_binding'], self.a.assigned[self.front])
        self.c._security_changed.clear()
        self.c.door_use('front', False)
        self.assertEqual((self.state(), self.c.door_names), ('off', frozenset()))    # before Access1 knows
        self.assertTrue(self.c._security_changed.is_set())
        self.c._report_security_once()
        self.assertEqual((self.a.grants, self.a.assigned), ({}, {}))

    def test_a_queued_request_stops_when_the_switch_goes_off(self):
        self.assigned()
        self.assertIsNotNone(self.c.enqueue(self.event()))
        self.c.door_use('front', False)
        self.assertEqual(self.c.present(self.c._queue.get_nowait())['state'], 'blocked')
        self.assertEqual(self.a.calls, [])

    def test_the_switch_goes_off_while_the_request_is_being_written(self):
        for silently in (False, True):      # also when the file changed without telling the connector
            with self.subTest(silently=silently):
                self.setUp(); self.assigned()
                reserve = self.c.journal.reserve

                def waiting(*args, **kwargs):
                    if silently:
                        self.profiles.on_change = lambda: None
                    self.profiles.set_door_use('front', False)
                    return reserve(*args, **kwargs)
                self.c.journal.reserve = waiting
                result = self.c.present(self.event())
                self.assertEqual((result['state'], result['reason']), ('blocked', 'mapping_or_camera_changed'))
                self.assertEqual(self.a.calls, [])

    def test_off_and_on_without_a_connection_never_brings_the_old_door_back(self):
        self.assigned()
        self.a.failure = OSError('offline')
        self.c.door_use('front', False); self.c._report_security_once()
        self.c.door_use('front', True); self.c._report_security_once()
        self.assertEqual((self.c.door_camera('front'), self.state()), (False, 'waiting_sync'))
        self.a.failure = None
        self.c._report_security_once()
        self.assertEqual((self.a.assigned, self.state()), ({}, 'waiting_assignment'))

    def test_without_a_connection_only_unchanged_doors_stay(self):
        self.assigned()
        for failure in (OSError('offline'), ValueError('access1_http_503'), ValueError('access1_http_429')):
            self.a.failure = failure
            self.assertFalse(self.c._report_security_once())
            self.assertTrue(self.c.door_camera('front'))

    def test_an_answer_that_cannot_be_trusted_stops_requests_until_a_complete_one(self):
        self.assigned()
        for failure, reason in ((DoorListError('x'), 'access1_answer_invalid'),
                                (ValueError('access1_http_409'), 'door_pool_outdated'),
                                (ValueError('access1_http_403'), 'access1_refused'),
                                (ValueError('access1_http_422'), 'access1_refused'),
                                (ValueError('access1_http_401'), 'access1_credentials_invalid')):
            with self.subTest(reason=reason, failure=str(failure)):
                self.assertIsNotNone(self.c.enqueue(self.event()))
                self.a.failure = failure
                self.assertFalse(self.c._report_security_once())
                self.assertEqual((self.c.not_ready(), self.state()), (reason, ('blocked', reason)))
                self.assertIn('front', self.c.door_names)                   # still shown
                self.assertEqual(self.c.present(self.c._queue.get_nowait())['reason'], reason)
                self.assertIsNone(self.c.enqueue(self.event()))
                self.a.failure = OSError('offline')                         # a lost connection changes nothing
                self.c._report_security_once()
                self.assertEqual(self.c.not_ready(), reason)
                self.a.failure = None
                self.assertTrue(self.c._report_security_once())
                self.assertIsNone(self.c.not_ready())
        self.assertEqual(self.a.calls, [])

    def test_requests_switched_off_in_access1_are_not_sent(self):
        self.assigned()
        self.a.enabled = False
        self.assertTrue(self.c._report_security_once())
        self.assertEqual(self.state(), ('blocked', 'access1_requests_disabled'))
        self.assertIsNone(self.c.enqueue(self.event()))
        self.a.enabled = True
        self.c._report_security_once()
        self.assertTrue(self.c.door_camera('front'))

    def test_an_older_access1_opens_nothing_and_a_newer_one_never_falls_back(self):
        old = Access1(version=None)
        self.c.connect(old); self.c.claims_ready = True
        self.c.door_use('front', True)
        self.assertTrue(self.c._report_security_once())
        self.assertEqual((self.state(), self.c.sync_mode), (('blocked', 'access1_update_required'), 'polling'))
        self.assertNotIn('door_pool', self.c.config)
        self.c._security_changed.clear()
        self.c._sync_round()
        self.assertFalse(self.c._security_changed.is_set())                 # it is asked at the normal pace
        old.version = 1                                                     # updated
        self.c._report_security_once(); old.assign(self.front); self.c._report_security_once()
        self.assertTrue(self.c.door_camera('front'))
        old.version = None                                                  # and restored to the old version
        for connector in (self.c, self.restarted(old)):
            self.assertFalse(connector._report_security_once())
            self.assertEqual(connector.not_ready(), 'access1_refused')

    def test_the_pool_is_the_same_after_a_restart(self):
        self.assigned()
        first, count = self.a.pools[-1], len(self.a.pools)
        again = self.restarted()
        self.assertEqual(again.not_ready(), 'door_list_unconfirmed')
        self.assertTrue(again._report_security_once())
        self.assertEqual((self.a.pools[-1], len(self.a.pools)), (first, count + 1))
        self.assertTrue(again.door_camera('front'))

    def test_an_unchanged_pool_keeps_its_revision_and_a_changed_one_always_grows(self):
        with patch('app.access1.time.time', return_value=1000.0):           # also within one second
            for enabled in (True, False, True):
                self.c.door_use('front', enabled)
                self.c._report_security_once(); self.c._report_security_once()
        revisions = [pool['revision'] for pool in self.a.pools]
        self.assertEqual(revisions, [1001, 1001, 1002, 1002, 1003, 1003])

    def test_a_restored_older_faceid_waits_for_the_administrator(self):
        self.assigned()
        stored = {path: path.read_bytes() for path in (self.c.path, self.profiles.path)}
        self.c.door_use('front', False); self.c._report_security_once()
        for path, content in stored.items():
            path.write_bytes(content)
        again = self.restarted()
        self.assertFalse(again._report_security_once())
        self.assertEqual(again.not_ready(), 'door_pool_outdated')
        again.door_use('front', False); again.door_use('front', True)
        with patch('app.access1.time.time', return_value=time.time() + 60):
            self.assertTrue(again._report_security_once())
        self.assertEqual(self.a.assigned, {})                               # and its reader is picked anew

    def test_unreadable_profiles_stop_requests_and_send_nothing(self):
        self.assigned()
        sent = len(self.a.pools)
        self.profiles.path.write_text('{')
        self.assertFalse(self.c._report_security_once())
        self.assertEqual((self.c.not_ready(), len(self.a.pools)), ('camera_settings_unreadable', sent))

    def test_a_lost_profile_file_is_not_an_empty_list(self):
        self.assigned()
        sent = len(self.a.pools)
        self.profiles.path.unlink()
        self.assertFalse(self.c._report_security_once())
        self.assertEqual((self.c.not_ready(), len(self.a.pools)), ('camera_settings_unreadable', sent))

    def test_a_pool_that_cannot_be_saved_is_not_sent(self):
        self.assigned()
        sent = len(self.a.pools)
        self.c.door_use('front', False)
        with patch('app.access1.atomic', side_effect=OSError('disk')):
            self.assertFalse(self.c._report_security_once())
        self.assertEqual((len(self.a.pools), self.c.door_names), (sent, frozenset()))
        self.assertTrue(self.c._report_security_once())
        self.assertEqual(self.a.grants, {})

    def test_a_change_during_the_exchange_is_not_confirmed_by_it(self):
        self.assigned()
        original = self.a.report_security

        def report(*args):
            answer = original(*args)
            self.profiles.set_door_use('front', False); self.profiles.set_door_use('front', True)
            return answer
        self.a.report_security = report
        self.c._security_changed.clear()
        self.c._report_security_once()
        self.assertEqual((self.c.door_camera('front'), self.c._security_changed.is_set()), (False, True))

    def test_a_camera_that_gets_another_id_is_another_door_camera(self):
        self.assigned()
        self.c.config['cameras'] = {'front': str(uuid4())}
        self.assertFalse(self.c.door_camera('front'))
        self.c._report_security_once()
        self.assertEqual(self.a.assigned, {})

    def test_a_refused_request_never_drops_the_assignment(self):
        self.assigned()
        self.a.call = Mock(side_effect=ValueError('access1_http_422'))
        self.assertEqual(self.c.present(self.event())['reason'], 'access1_http_422')
        self.assertEqual(self.c.not_ready(), 'door_list_unconfirmed')
        self.assertEqual(self.c.assignment('front')[0], self.a.assigned[self.front])

    def test_what_the_installer_sees_when_the_camera_itself_is_the_problem(self):
        self.assigned()
        self.processor.camera_enabled.return_value = False
        self.assertEqual(self.state(), ('blocked', 'camera_disabled'))
        self.processor.camera_enabled.return_value = True
        self.processor.liveness.enabled = False
        self.assertEqual(self.state(), ('blocked', 'liveness_unavailable'))
        self.processor.liveness.enabled = True
        self.processor.frigate.verify_tls = False
        self.assertEqual(self.state(), ('blocked', 'camera_transport_untrusted'))
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='frigate_restream')
        self.assertEqual(self.state(), ('blocked', 'camera_changed'))        # 7.6.18: another kind of picture
        self.c.door_use('front', True)
        self.assertEqual(self.state(), ('blocked', 'local_network_trust_required'))
        self.c.transport = None; self.c.forget_door_cameras()
        self.assertEqual((self.state(), self.c.door_names), (('blocked', 'camera_changed'), frozenset()))

    def test_an_upgrade_opens_nothing_and_names_the_old_doors(self):
        path = self.c.path
        path.write_text(json.dumps({'instance_id': self.c.config['instance_id'], 'cameras': {'front': self.front},
                                    'door_cameras': [self.front], 'door_pairing': 'p', 'request_journal': True}))
        again = self.restarted()
        self.assertTrue(again._report_security_once())
        self.assertEqual((again.door_names, self.a.grants, again.status()['door_before']), (frozenset(), {}, ['front']))
        again = self.restarted()
        self.assertEqual(again.status()['door_before'], ['front'])          # until somebody decided
        again.door_use('front', False)
        self.assertEqual(self.restarted().status()['door_before'], [])

    def test_changes_from_every_side_never_deadlock_or_revive_a_door(self):
        self.assigned()
        stop = threading.Event()

        def run(action):
            while not stop.is_set():
                action()
        workers = [threading.Thread(target=run, args=(action,), daemon=True) for action in (
            self.c._report_security_once, self.c.status, self.c.directory, lambda: self.c.present(self.event()))]
        for worker in workers:
            worker.start()
        for number in range(40):
            self.c.door_use('front', number % 2 == 0)
            if number % 2:
                self.assertEqual(self.c.door_names, frozenset())
        stop.set()
        for worker in workers:
            worker.join(10)
            self.assertFalse(worker.is_alive())


class ApiTests(Exchange):
    def test_the_switch_over_http(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.access1 import register_access1_routes
        from app.access1_admin import require_pairing_admin
        self.processor.access1 = self.c
        app = FastAPI()
        register_access1_routes(app, self.processor, self.gallery, self.root)
        client = TestClient(app)

        def post(**body):
            answer = client.post('/api/access1/door-camera', json=body)
            return answer.status_code, answer.json()
        self.assertIn(post(camera='front', enabled=True)[0], (401, 403))
        self.assertEqual(self.profiles.door_grants(), {})
        app.dependency_overrides[require_pairing_admin] = lambda: 'admin'
        self.profiles.update('lobby', min_face_px=40, role='entry', liveness_mode='local_only')
        self.c.config['cameras']['lobby'] = str(uuid4())
        self.assertEqual(post(camera='front', enabled=True), (200, {'state': 'waiting_sync', 'reason': 'door_list_unconfirmed'}))
        self.assertEqual(post(camera='lobby', enabled=True), (409, {'detail': 'local_only'}))
        self.assertEqual(post(camera='lobby', enabled=True, end_local_only=True)[0], 200)
        self.assertEqual(post(camera='nobody', enabled=True)[0], 404)
        self.assertEqual(post(camera='front', enabled='yes')[0], 422)
        self.assertEqual(post(camera='front', enabled=False), (200, {'state': 'off', 'reason': None}))
        self.assertNotIn('activation', client.get('/api/access1').text)
        self.c.transport = None
        self.assertEqual(post(camera='front', enabled=True), (409, {'detail': 'access1_not_connected'}))
        self.assertEqual(post(camera='lobby', enabled=False)[0], 200)


class CameraTests(minutes.loop.DoorCamera, unittest.TestCase):
    """Minutes at a real camera with the real trigger, observer, decision and connector."""
    WHO, ALICE = minutes.DoorTests.WHO, minutes.DoorTests.ALICE
    save = staticmethod(minutes.DoorTests.save)
    recognize, look = minutes.DoorTests.recognize, minutes.DoorTests.look
    BOB, STRANGER = ('bob', 100, True), ('stranger', 100, True)

    def setUp(self):
        minutes.DoorTests.setUp(self)
        self.m._quality = lambda *args: minutes.CLEAR
        self.a, self.c = Access1(), self.integration
        self.camera = self.c.config['cameras']['front'] = str(uuid4())
        wire(self.c, self.p.camera_profiles, self.a)
        self.p.camera_profiles.door_frigate = lambda: 'frigate.invalid'
        self.p.client = Mock()
        self.p._publish_recognition, self.p._publish_notification = Mock(), Mock()

    def mode(self, liveness, **wakeup):
        self.profiles.update('front', min_face_px=24, role='entry', liveness_mode=liveness)
        if wakeup:
            self.profiles.set_wakeup('front', **wakeup)
        self.p.audit = minutes.AuditStore(self.root / f'{uuid4()}.db')
        self.w = self.door()

    def door_on(self):
        self.profiles.set_door_use('front', True, end_local_only=True)
        self.c._report_security_once()
        self.w = self.door()

    def people(self):
        self.p._audit_flush()
        return [row['person'] for row in reversed(self.p.audit.recent()) if row['status'] == 'recognized']

    def quiet(self):
        self.assertEqual(self.requests, [])
        self.assertFalse(self.m.native.claims.get('front'))
        self.assertEqual(self.a.calls, [])
        for silent in (self.p.client.publish, self.p._publish_recognition, self.p._publish_notification):
            silent.assert_not_called()

    def test_a_local_only_camera_asks_nothing_whatever_access1_assigned(self):
        self.mode('local_only')
        self.c._report_security_once()
        self.look(3, self.ALICE)
        self.c._doors, self.c._bindings = {self.camera: 'old'}, {self.camera: 'old'}    # a reader from before
        self.look(12); self.look(3, self.ALICE)
        self.profiles.update('front', min_face_px=32, role='entry', liveness_mode='local_only')
        self.w = self.door()
        self.look(12); self.look(3, self.ALICE)
        self.assertEqual(self.profiles.get('front')['liveness_mode'], 'local_only')
        self.assertEqual(self.people(), ['Alice'] * 3)
        self.quiet()

    def test_no_request_before_the_assignment_and_exactly_one_after(self):
        self.mode('local_only'); self.door_on()
        self.assertEqual(self.look(3, self.ALICE), [])
        self.look(12)
        self.a.assign(self.camera); self.c._report_security_once()
        self.assertEqual(self.look(5, self.ALICE), ['alice'])
        self.look(12)
        self.profiles.set_door_use('front', False)
        self.assertEqual(self.look(5, self.ALICE), [])

    def test_a_switch_during_the_samples_starts_them_again(self):
        self.mode('required'); self.door_on()
        self.a.assign(self.camera); self.c._report_security_once()
        self.assertEqual(self.look(.5, self.ALICE), [])                         # two of three pictures
        self.profiles.set_door_use('front', False)
        self.assertEqual(self.look(.5, self.ALICE), [])
        self.door_on(); self.a.assign(self.camera); self.c._report_security_once()
        self.assertEqual(self.look(.5, self.ALICE), [])                         # the old two do not count
        self.assertEqual(self.look(2, self.ALICE), ['alice'])

    def replaced(self, *after, rewake=0):
        self.mode('local_only', rewake_seconds=rewake)
        self.look(5, self.ALICE)
        for person, seconds in after:
            self.look(seconds, person)
        self.look(12)
        self.quiet()
        return self.people()

    def test_the_next_person_in_the_same_place_is_seen_without_an_empty_picture(self):
        self.assertEqual(self.replaced((self.BOB, 4)), ['Alice', 'Bob'])

    def test_nor_does_the_delay_after_a_recognition_hide_them(self):
        self.assertEqual(self.replaced((self.BOB, 4), rewake=30), ['Alice', 'Bob'])

    def test_a_long_stay_is_one_visit(self):
        self.assertEqual(self.replaced((self.ALICE, 60)), ['Alice'])
        self.assertEqual(self.w.wakes, 1)

    def test_one_unclear_look_does_not_split_a_visit(self):
        self.assertEqual(self.replaced((self.STRANGER, .25), (self.ALICE, 10)), ['Alice'])
        self.assertEqual(self.w.wakes, 1)

    def test_a_stranger_in_the_same_place_is_not_the_person_before(self):
        self.assertEqual(self.replaced((self.STRANGER, 6)), ['Alice'])
        self.assertEqual(self.w.wakes, 2)

    def test_beside_somebody_else_only_the_replaced_one_changes(self):
        guard = ('bob', 600, True)
        self.mode('local_only')
        self.look(5, self.ALICE, guard); self.look(6, self.STRANGER, guard); self.look(12)
        self.assertEqual(sorted(self.people()), ['Alice', 'Bob'])
        self.assertEqual(self.w.wakes, 3)
        self.quiet()

    def test_the_look_costs_one_vector_a_second_and_no_liveness(self):
        self.mode('local_only')
        self.look(5, self.ALICE)
        self.engine.embed_face, self.p.liveness.analyze = Mock(side_effect=self.engine.embed_face), Mock()
        self.look(20, self.ALICE)
        self.assertLessEqual(self.engine.embed_face.call_count, 21)
        self.assertGreaterEqual(self.engine.embed_face.call_count, 15)
        self.p.liveness.analyze.assert_not_called()


class CalibrationTests(unittest.TestCase):
    @staticmethod
    def rows(known=10, strangers=10):
        """Codex's case: the known people score 0.45, one of them as somebody else."""
        def event(number, truth, person, score, margin):
            look = {'person': person, 'score': score, 'margin': margin, 'status': 'recognized_candidate'}
            return {'event': {'event_id': str(number), 'ground_truth': truth, 'camera': 'front', 'start_ts': 1e9},
                    'observations': [look, dict(look)]}
        people = [event(n, 'Alice', 'Bob' if n == 0 else 'Alice', .45, .21) for n in range(known)]
        return people + [event(-n - 1, UNKNOWN_LABEL, 'Alice', .30, .01) for n in range(strangers)]

    @staticmethod
    def report(rows, threshold=.5, margin=.08, **kwargs):
        return build_calibration_report(rows, current_threshold=threshold, current_margin=margin, confirmations=2, **kwargs)

    def test_a_wrong_name_is_never_traded_for_more_right_ones(self):
        report = self.report(self.rows())
        self.assertEqual((report['ready'], report['recommended']), (True, None))
        good = [row for row in self.rows() if row['observations'][0]['person'] != 'Bob']
        self.assertEqual(self.report(good)['recommended']['threshold'], .44)        # the same without the mistake

    def test_a_stricter_setting_that_removes_mistakes_is_offered(self):
        rows = self.rows()
        rows.append({'event': {**rows[0]['event'], 'ground_truth': UNKNOWN_LABEL},
                     'observations': [{'person': 'Alice', 'score': .55, 'margin': .3}] * 2})
        proposed = self.report(rows)['recommended']
        self.assertGreater(proposed['threshold'], .55)
        self.assertEqual((proposed['false_accepts'], proposed['false_identifications']), (0, 0))

    def test_nothing_safe_or_better_leaves_the_settings(self):
        def scored(truth):
            return [{**row, 'observations': [{'person': 'Alice', 'score': .95, 'margin': .5}] * 2}
                    for row in self.rows() if row['event']['ground_truth'] == truth]
        self.assertIsNone(self.report(scored(UNKNOWN_LABEL))['recommended'])
        self.assertIsNone(self.report(scored('Alice'))['recommended'])

    def test_a_weaker_setting_needs_no_wrong_name_at_all_and_a_stricter_one_no_new_one(self):
        def looks(*scores):
            return [{'person': person, 'score': score, 'margin': margin} for person, score, margin in scores]
        wrong_now = {'event': self.rows()[0]['event'], 'observations': looks(('Bob', .9, .5), ('Bob', .9, .5))}
        good = [row for row in self.rows() if row['observations'][0]['person'] != 'Bob']
        self.assertIsNone(self.report([*good, wrong_now])['recommended'])
        # Stricter: the stranger is gone, but Alice's own pictures too, and Bob's are left.
        turns = {'event': self.rows()[0]['event'],
                 'observations': looks(*[('Alice', .55, .1)] * 3, *[('Bob', .9, .5)] * 2)}
        stranger = {'event': {**self.rows()[0]['event'], 'ground_truth': UNKNOWN_LABEL},
                    'observations': looks(*[('Alice', .55, .1)] * 2)}
        report = self.report([turns, stranger])
        self.assertEqual((report['current']['tar'], report['current']['false_accepts'], report['recommended']), (1, 1, None))

    def test_only_the_present_recommendation_can_be_applied(self):
        from fastapi.testclient import TestClient
        from app.webui import build_app
        rows = [row for row in self.rows(40, 70) if row['observations'][0]['person'] != 'Bob']
        with tempfile.TemporaryDirectory() as folder:
            processor = Mock(match_thr=.5, match_margin=.08, unknown_thr=.35, min_confirmations=2, camera_profiles=None, access_control=None)
            processor.audit.labeled_events.return_value = rows
            cfg = {'faceid': {}}
            with patch('app.webui.register_access1_routes'):
                client = TestClient(build_app(cfg, Mock(), Mock(), processor, Path(folder),
                                              Path(__file__).parents[1] / 'static'))

            def apply(threshold, margin):
                answer = client.post('/api/calibration/apply', json={'threshold': threshold, 'margin': margin})
                return answer.status_code, answer.json()
            proposed = client.get('/api/calibration').json()['recommended']
            self.assertEqual(apply(.4, .0), (409, {'detail': 'recommendation_changed'}))
            processor.audit.labeled_events.return_value = rows[:99]
            self.assertEqual(apply(proposed['threshold'], proposed['margin']), (409, {'detail': 'not_enough_events'}))
            processor.audit.labeled_events.return_value = self.rows(40, 70)         # one label corrected meanwhile
            self.assertEqual(apply(proposed['threshold'], proposed['margin']), (409, {'detail': 'recommendation_changed'}))
            processor.audit.labeled_events.return_value = rows
            self.assertEqual(apply(proposed['threshold'], proposed['margin'])[0], 403)      # nobody signed in
            self.assertEqual(cfg, {'faceid': {}})
            with patch('app.access1_admin.require_pairing_admin', AsyncMock(return_value='admin')):
                self.assertEqual(apply(proposed['threshold'], proposed['margin'])[0], 200)
            self.assertEqual((cfg['faceid']['match_threshold'], cfg['faceid']['match_margin']),
                             (proposed['threshold'], proposed['margin']))

    def test_it_never_goes_below_the_unknown_limit(self):
        good = [row for row in self.rows() if row['observations'][0]['person'] != 'Bob']
        self.assertIsNone(self.report(good, unknown_threshold=.45)['recommended'])


if __name__ == '__main__':
    unittest.main()
