"""7.6.17: a door permission that was interrupted, revoked or given for another picture never comes back
by itself. Beside Codex's own cases of 20 Dec 2026 in test_7617_codex.py."""
import io
import json
import tarfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

import test_7616 as suite
import test_stream_observation as stream
from app import setup_wizard
from app.gallery import Gallery
from app.access1_transport import DoorListError
from app.calibration import UNKNOWN_LABEL
from app.camera_profiles import DOOR_KEY, restored_profiles

ADMIN = 'app.access1_admin.require_pairing_admin'


class BreakTests(suite.Exchange):
    """What was seen or asked before an interruption of the right to ask."""

    def test_only_a_confirmed_interruption_makes_older_pictures_worthless(self):
        self.assigned()
        before = self.c.assignment('front')
        for failure in (None, OSError('offline'), ValueError('access1_http_503'), ValueError('access1_http_429'), None):
            self.a.failure = failure
            self.c._report_security_once()
            self.assertEqual(self.c.assignment('front'), before)
        self.profiles.update('front', min_face_px=60, role='exit')
        self.c._report_security_once()
        self.assertEqual(self.c.assignment('front'), before)

    def test_a_refused_request_and_damaged_settings_are_interruptions_too(self):
        self.assigned()

        def refuse():
            call, self.a.call = self.a.call, Mock(side_effect=ValueError('access1_http_422'))
            self.c.present(self.event())
            self.a.call = call

        def damage():
            good = self.profiles.path.read_text()
            self.profiles.path.write_text('{"front": null}')
            self.c.grants_changed()
            self.profiles.path.write_text(good)
        for interrupt in (refuse, damage):
            with self.subTest(interrupt=interrupt.__name__):
                self.c.enqueue(dict(self.event(), event_id=interrupt.__name__))
                job = self.c._queue.get_nowait()
                interrupt()
                self.assertEqual(self.c.status()['damaged_profile'], 'front' if interrupt is damage else None)
                self.assertTrue(self.c._report_security_once())
                self.assertIsNone(self.c.not_ready())
                self.assertEqual(self.c.present(job)['reason'], 'camera_reassigned')
        self.assertEqual(self.a.calls, [])
        self.assertEqual(self.c.present(dict(self.event(), event_id='fresh'))['state'], 'accepted')

    def test_disconnecting_between_the_two_first_questions_sends_no_list(self):
        self.c.door_use('front', True)
        ask = self.a.report_security

        def report(*args):
            answer = ask(*args)
            self.c.transport = None
            return answer
        self.a.report_security = report
        self.assertFalse(self.c._report_security_once())
        self.assertEqual(self.a.pools, [])


class ReplacedTests(unittest.TestCase):
    def test_the_next_person_does_not_wait_also_when_they_step_aside(self):
        import test_6100 as native
        w, source = native.watcher(liveness_mode='local_only', rewake_seconds=30)
        w.frame([native.face(300, 400, 400, 520)], native.SHAPE, 0, 0)
        source.done.add(w.people[0].event); source.left = lambda *args: None
        w._end(w.people[0], 'face_track_changed', .25)
        w.frame([native.face(1500, 400, 1600, 520)], native.SHAPE, .5, .5)
        self.assertEqual([s['kind'] for s in source.sent].count('new'), 2)


class SnapshotTests(unittest.TestCase):
    def test_a_picture_event_starts_over_after_an_interruption(self):
        fixture = stream.StreamTests('test_bystander_can_be_present_without_receiving_event')
        fixture.setUp(); self.addCleanup(fixture.doCleanups)
        p = fixture.p
        fixture.profiles.update('front', min_face_px=24, role='entry', observation_source='snapshots')
        door = [('reader', 1)]
        p.stream_observations.assignment = lambda camera: door[0]
        st = p._new_event_state('event', 'front', start_time=time.time(), record=False)
        image = stream.np.zeros((100, 100, 3), stream.np.uint8)

        def picture(n):
            p._process_face('event', st, image, fixture.face(n), source='secure_live_snapshot')
            return len(st['liveness_history'])
        self.assertEqual(picture(1), 1)
        door[0] = ('reader', 2)                         # Access1's answer was invalid meanwhile
        self.assertEqual([picture(2), picture(3)], [0, 1])
        self.assertEqual(len(st['decision'].observations), 1)


class OutdatedPoolTests(suite.Exchange):
    """FaceID came back from an older state than Access1 knows."""

    def outdated(self, clock_ahead):
        self.assigned()
        self.a.revision = int(time.time()) + clock_ahead
        self.a.grants = {'somebody': 'newer'}

        def report(*args):
            try:
                return Access1.report_security(self.a, *args)
            except ValueError as refusal:
                refusal.revision = self.a.revision
                raise
        Access1 = type(self.a)
        self.a.report_security = report
        self.assertFalse(self.c._report_security_once())
        self.assertEqual(self.c.not_ready(), 'door_pool_outdated')

    def test_the_next_switch_counts_also_when_the_clock_is_behind(self):
        self.outdated(1_000_000)
        self.c.door_use('front', False)
        self.assertTrue(self.c._report_security_once())
        self.assertEqual((self.a.grants, self.c.not_ready()), ({}, None))

    def test_nothing_but_the_administrators_switch_replaces_the_newer_list(self):
        self.outdated(10)
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='direct_rtsp',
                             direct_rtsp_url='rtsp://192.168.1.9/ch1')          # ends the permission by itself
        with patch('app.access1.time.time', return_value=time.time() + 3600):
            for _ in range(3):
                self.assertFalse(self.c._report_security_once())
        self.assertEqual(self.a.grants, {'somebody': 'newer'})

    def test_access1s_revision_is_read_from_its_refusal(self):
        fixture = suite.WireTests('test_the_agreed_exchange')
        fixture.setUp(); self.addCleanup(fixture.doCleanups)
        fixture.response.status = 409
        for body, revision in ((b'{"detail":{"door_pool_revision":77}}', 77), (b'{"door_pool_revision":78}', 78),
                               (b'{"detail":"old"}', 0), (b'[]', 0), (b'<html>', 0), (b'{"door_pool_revision":true}', 0)):
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, 'access1_http_409') as refused:
                fixture.ask(body)
            self.assertEqual(refused.exception.revision, revision)


class RestoreTests(suite.PermissionTests):
    """An older file that is put back."""

    def apply(self):
        setup_wizard.apply_setup(self.path.parent, self.profiles, {'cameras': {'front': None}})

    def test_an_undo_keeps_what_was_switched_since(self):
        self.profiles.set_door_use('front', True)
        self.apply()
        self.profiles.set_door_use('front', False)
        self.profiles.set_door_use('lobby', True, end_local_only=True)
        granted = self.profiles.door_grants()
        setup_wizard.rollback(self.path.parent, self.profiles)
        self.assertEqual((self.profiles.door_grants(), set(granted)), (granted, {'lobby'}))

    def test_an_undo_that_is_itself_interrupted_gives_nothing_back(self):
        self.profiles.set_door_use('front', True)
        self.apply()
        self.profiles.set_door_use('front', False)
        data = self.path.parent
        with patch.object(Path, 'unlink', side_effect=RuntimeError('power loss')), self.assertRaises(RuntimeError):
            setup_wizard.rollback(data, self.profiles)
        self.assertTrue(setup_wizard.recover_interrupted_apply(data))
        self.assertEqual(self.profiles.door_grants(), {})

    def test_an_undo_does_not_end_local_only(self):
        self.apply()
        self.profiles.update('front', min_face_px=40, role='entry', liveness_mode='local_only')
        setup_wizard.rollback(self.path.parent, self.profiles)
        self.assertEqual(self.mode('front'), 'local_only')

    def test_an_undo_to_no_file_keeps_the_present_decisions(self):
        grant = {'activation_id': 'a', 'pairing': 'p', 'source': 'frigate'}
        now = {'front': {DOOR_KEY: grant, 'role': 'entry'}, 'lobby': {'liveness_mode': 'local_only'}, 'yard': {'role': 'exit'},
               'nvr': {'direct_camera': True, 'liveness_mode': 'local_only'}}
        self.assertEqual(restored_profiles({}, now), {'front': {DOOR_KEY: grant}, 'lobby': {'liveness_mode': 'local_only'}})
        self.assertEqual(restored_profiles(now, {})['front'], {'role': 'entry'})

    def test_the_old_camera_address_does_not_bring_the_permission_back(self):
        self.profiles.add_direct_camera('nvr', 'rtsp://192.168.1.5/ch1')
        self.profiles.set_door_use('nvr', True)
        for address in ('ch2', 'ch1'):
            self.profiles.add_direct_camera('nvr', f'rtsp://192.168.1.5/{address}')
            self.assertEqual(self.profiles.door_grants(), {})
        self.assertTrue(self.profiles.get('nvr')['access1_door_lapsed'])
        self.profiles.set_door_use('nvr', True)
        self.assertEqual(set(self.profiles.door_grants()), {'nvr'})

    def test_returning_to_the_old_frigate_stream_does_not_either(self):
        for alias in ('front', 'front_sub', 'front'):
            setup_wizard.apply_setup(self.path.parent, self.profiles, {'streams': {'front': alias}})
            self.assertEqual(self.profiles.door_grants(), {})
            if alias == 'front' and not self.profiles.get('front').get('access1_door_lapsed'):
                self.profiles.set_door_use('front', True)
                self.assertEqual(set(self.profiles.door_grants()), {'front'})

    def test_a_site_file_holds_the_cameras_own_setting(self):
        self.profiles.set_door_use('lobby', True, end_local_only=True)
        site = setup_wizard.export_site({}, self.path.parent, self.profiles, '7.6.17')
        self.assertEqual(site['cameras']['lobby']['liveness_mode'], 'local_only')

    def test_a_source_changed_by_hand_in_the_file_ends_it(self):
        self.profiles.set_door_use('front', True)
        stored = json.loads(self.path.read_text())
        stored['front']['restream_alias'] = 'back'
        self.path.write_text(json.dumps(stored))
        self.assertEqual(self.profiles.door_grants(), {})

    def test_what_a_save_or_file_does_not_mention_stays(self):
        self.profiles.update('lobby', min_face_px=48, role='exit')
        self.profiles.update('front', min_face_px=48, role='exit', liveness_mode='required')
        self.profiles.update('front', min_face_px=48, role='exit')
        self.assertEqual((self.mode('lobby'), self.mode('front')), ('local_only', 'required'))
        self.profiles.update('lobby', min_face_px=48, role='intercom', mode='intercom')
        self.assertEqual(self.mode('lobby'), 'local_only')
        self.profiles.update('front', min_face_px=48, role='exit', liveness_mode='off')
        self.profiles.update('front', min_face_px=48, role='intercom', mode='intercom')
        self.assertEqual(self.mode('front'), 'required')                    # a new intercom starts strict
        site = {'format': 'faceid-site', 'version': 1, 'cameras': {'lobby': {'min_face_px': 72}}}
        setup_wizard.import_site({}, self.path.parent, self.profiles, site, {'lobby'}, apply=True)
        lobby = self.profiles.get('lobby')
        self.assertEqual((lobby['min_face_px'], lobby['role'], lobby['mode'], lobby['liveness_mode']),
                         (72, 'intercom', 'intercom', 'local_only'))

    def test_a_file_that_would_end_local_only_says_so(self):
        site = {'format': 'faceid-site', 'version': 1, 'cameras': {'lobby': {'min_face_px': 72, 'liveness_mode': 'required'}}}
        result = setup_wizard.import_site({}, self.path.parent, self.profiles, site, {'lobby'}, apply=True)
        self.assertEqual(result['warnings'], [{'camera': 'lobby', 'reason': 'local_only_kept'}])
        self.assertEqual(self.mode('lobby'), 'local_only')

    def test_one_damaged_camera_is_named_and_can_be_repaired(self):
        self.profiles.set_door_use('front', True)
        stored = json.loads(self.path.read_text())
        for damage in (None, [], {**stored['front'], DOOR_KEY: True}, {**stored['front'], DOOR_KEY: {'activation_id': 'a'}}):
            with self.subTest(damage=damage):
                self.path.write_text(json.dumps({**stored, 'front': damage}))
                with self.assertRaises(OSError) as fault:
                    self.profiles.door_grants()
                self.assertEqual(fault.exception.camera, 'front')
                self.profiles.update('front', min_face_px=40, role='entry')
                self.assertEqual(self.profiles.door_grants(), {})
        self.path.write_text(json.dumps({**stored, 'front': {**stored['front'], DOOR_KEY: True}}))
        self.profiles.set_door_use('front', False)
        self.assertEqual(self.profiles.door_grants(), {})


for _name in dir(suite.PermissionTests):        # only its set-up is needed here
    if _name.startswith('test_'):
        setattr(RestoreTests, _name, None)


class PageTests(suite.Exchange):
    """The same rules over HTTP."""

    def client(self, **processor):
        from app.webui import build_app
        self.processor.access_control = None
        self.processor.camera_profiles = self.profiles
        for name, value in dict(match_thr=.5, match_margin=.08, unknown_thr=.35, min_confirmations=2, max_attempts=8,
                                **processor).items():
            setattr(self.processor, name, value)
        self.cfg = {'faceid': {}}
        with patch('app.webui.register_access1_routes'):
            return TestClient(build_app(self.cfg, Mock(), Gallery(self.root), self.processor, self.root, Path(__file__).parents[1] / 'static'))

    def test_door_settings_need_an_administrator(self):
        client = self.client()
        for change in ({'match_threshold': .3}, {'match_margin': 0}, {'unknown_threshold': .2}, {'min_confirmations': 1},
                       {'match_top_k': 1}, {'stream_lag_check': 'follow'}):
            self.assertEqual(client.post('/api/settings', json=change).status_code, 403)
        self.assertEqual(self.cfg, {'faceid': {}})
        self.assertEqual(client.post('/api/settings', json={'match_threshold': .5, 'backup_keep': 5}).status_code, 200)
        with patch(ADMIN, AsyncMock(return_value='admin')):
            self.assertEqual(client.post('/api/settings', json={'match_threshold': .6}).status_code, 200)
        self.assertEqual(self.cfg['faceid']['match_threshold'], .6)

    def test_a_backup_brings_no_permission_back(self):
        self.assigned()
        backup = self.profiles.path.read_bytes()
        self.c.door_use('front', False)                     # Access1 has not heard it yet
        content = io.BytesIO()
        with tarfile.open(fileobj=content, mode='w:gz') as tar:
            info = tarfile.TarInfo('system/camera_profiles.json'); info.size = len(backup)
            tar.addfile(info, io.BytesIO(backup))
            people = tarfile.TarInfo('persons'); people.type = tarfile.DIRTYPE
            tar.addfile(people)
        answer = self.client().post('/api/restore', files={'file': ('b.tar.gz', content.getvalue())})
        self.assertEqual(answer.status_code, 200)
        self.assertEqual((self.profiles.get('front')['min_face_px'], self.profiles.door_grants()), (40, {}))
        self.c._report_security_once()
        self.assertEqual((self.a.assigned, self.c.door_names), ({}, frozenset()))

    def test_only_a_stream_of_this_camera_can_be_chosen(self):
        from fastapi import FastAPI
        from app.access1_admin import require_setup_admin
        from app.setup_api import register
        self.processor.camera_profiles = self.profiles
        self.processor.frigate.config.return_value = {
            'cameras': {'front': {}, 'back': {}}, 'go2rtc': {'streams': {'front': [], 'front_sub': [], 'back': []}}}
        app = FastAPI()
        register(app, {'faceid': {}}, Mock(), self.gallery, self.processor, self.root)
        app.dependency_overrides[require_setup_admin] = lambda: 'admin'
        client = TestClient(app)
        for alias, status in (('front_sub', 200), ('back', 400), (None, 200)):
            self.assertEqual(client.post('/api/setup/apply', json={'streams': {'front': alias}}).status_code, status, alias)


class CalibrationTests(suite.CalibrationTests):
    def test_events_without_compared_faces_are_counted_apart(self):
        rows = self.rows(12, 12)
        empty = [{'event': rows[0]['event'], 'observations': observations} for observations in (
            [], [{'person': None, 'score': 0, 'status': 'no_face'}] * 3, [{'person': 'Alice', 'score': .7, 'margin': .2}],
            [{'person': 'Alice', 'score': .7, 'margin': .2, 'status': 'duplicate'}] * 4,
            [{'person': None, 'score': 2, 'status': 'others_at_door'}] * 2)]
        report = self.report(rows + empty)
        self.assertEqual((report['labeled_events'], report['unusable_events'], report['current']['events']), (29, 5, 24))
        low = [{'event': rows[0]['event'], 'observations': [{'person': 'Alice', 'score': .05, 'margin': 0}] * 2}]
        self.assertEqual(self.report(rows + low)['unusable_events'], 0)         # a miss, not an empty event

    def test_a_weaker_setting_may_let_no_stranger_in(self):
        rows = [row for row in self.rows(40, 99) if row['observations'][0]['person'] != 'Bob']
        stranger = {'event': {**rows[0]['event'], 'ground_truth': UNKNOWN_LABEL},
                    'observations': [{'person': 'Alice', 'score': .46, 'margin': .3}] * 2}
        self.assertIsNone(self.report([*rows, stranger])['recommended'])        # one in 100 met the old target
        for look in stranger['observations']:
            look.update(score=.9, margin=.5)            # let in already now: not a reason to go weaker
        self.assertIsNone(self.report([*rows, stranger])['recommended'])


for _name in dir(suite.CalibrationTests):
    if _name.startswith('test_'):
        setattr(CalibrationTests, _name, None)


if __name__ == '__main__':
    unittest.main()
