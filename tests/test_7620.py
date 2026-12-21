"""7.6.20: no second door request while somebody stays, lost camera fields, a refusal the disk did not
take, and restores that cannot mix two sites. Beside Codex's own cases in test_7620_codex*.py."""
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

import test_7616 as suite
import test_7617 as fixes
import test_7618 as streams
import test_768 as doors
from app import restore
from app.access1 import Access1Integration, atomic
from app.backup_util import build_backup_gz
from app.camera_profiles import DOOR_KEY
from app.main import restore_audit
from app.native_source import AWAY_SECONDS, RESTORED_CLAIM
from app.audit import AuditStore
from app.webui import build_app
from test_7619 import FULL, STATIC, Site, archive


class StillHereTests(doors.DoorTests):
    """Alice asked for the door. Then she is in view without a name."""
    NEAR = (('alice', 400, True), ('bob', 450, True))       # 40 px faces, 10 px apart: neither gets a name
    POSTERS = (('stranger', 100, False), ('stranger', 300, False), ('stranger', 500, False))

    def setUp(self):
        super().setUp()
        self.looks = []
        real = self.m.resembles

        def resembles(camera, image, face):
            self.looks.append(self.clock)
            return real(camera, image, face)
        self.m.resembles = resembles

    def test_two_people_close_together_are_not_gone(self):
        self.assertEqual(self.look(3, ('alice', 400, True)), ['alice'])
        self.look(3, self.GUARD)
        self.assertEqual(self.look(40, *self.NEAR), [])
        self.assertEqual(self.look(4, ('alice', 100, True), ('bob', 450, True)).count('alice'), 0)
        self.assertGreater(len(self.looks), 10)
        self.assertGreaterEqual(min(b - a for a, b in zip(self.looks, self.looks[1:])), 1.0)     # one face a second

    def test_every_face_without_a_name_gets_its_turn(self):
        self.look(3, ('alice', 450, True)); self.look(3, self.GUARD)
        self.assertEqual(self.look(40, ('bob', 400, True), ('alice', 450, True)), [])
        self.assertEqual(self.look(4, ('alice', 700, True)), [])

    def test_only_somebody_who_is_missing_is_looked_for(self):
        self.look(3, self.ALICE)
        self.look(15, self.ALICE, ('stranger', 500, True), ('bob', 550, True))
        self.assertEqual(self.looks, [])
        self.m.native.claims['front']['alice'][:2] = [RESTORED_CLAIM, 3.0]      # from before a restart: as in `present`
        self.assertEqual(self.m.native.missing('front'), {})

    def test_the_first_second_of_a_new_face_is_the_recognitions(self):
        self.look(3, ('alice', 100, True), self.POSTER); self.look(3, self.POSTER)
        self.look(1, *self.NEAR, self.POSTER)
        self.assertEqual(self.looks, [])
        self.look(1, *self.NEAR, self.POSTER)
        self.assertEqual(len(self.looks), 1)

    def test_a_fourth_face_is_not_gone(self):
        self.assertEqual(self.look(3, ('alice', 700, True)), ['alice'])
        self.look(4, *self.POSTERS)
        self.assertEqual(self.look(40, *self.POSTERS, ('alice', 700, True)), [])
        self.assertEqual(self.look(4, ('alice', 700, True)), [])

    def test_who_left_may_ask_again_whoever_stays(self):
        for others in ((('stranger', 400, True), ('bob', 450, True)), self.POSTERS):
            with self.subTest(others=others):
                self.look(15)
                self.assertIn('alice', self.look(3, ('alice', 700, True)))
                self.look(AWAY_SECONDS + .5, *others)
                self.assertIn('alice', self.look(4, ('alice', 700, True)))

    def test_a_portrait_from_before_the_request_keeps_nobody(self):
        wall = (('alice', 400, False), ('bob', 450, True))
        self.look(5, *wall)
        self.assertIn('alice', self.look(3, *wall, ('alice', 100, True)))
        self.look(AWAY_SECONDS + 1, *wall)
        self.assertTrue(self.looks)
        self.assertIn('alice', self.look(3, *wall, ('alice', 100, True)))

    def test_a_weak_resemblance_keeps_nobody(self):
        self.look(3, ('alice', 400, True)); self.look(3, self.GUARD)
        self.gallery.match_candidates.side_effect = lambda vector, limit: [('alice', 'Alice', .49), ('other', 'Other', .1)]
        self.look(8, *self.NEAR)
        self.assertTrue(self.looks)
        self.assertNotIn('alice', self.m.native.claims['front'])

    def test_the_next_visitor_is_never_kept_waiting_by_it(self):
        self.look(3, self.ALICE)
        self.look(3)
        self.assertEqual(self.look(3, ('bob', 100, True)), ['bob'])         # alone: no look at all
        self.look(3, ('alice', 700, True), ('bob', 100, True))
        self.assertEqual(self.looks, [])
        order = []
        frame, hint = self.m.local_frame, self.w._still_here
        self.m.local_frame = lambda *args: (order.append('recognition'), frame(*args))
        self.w._still_here = lambda *args: (order.append('look'), hint(*args))
        self.look(1, *self.NEAR)
        self.assertEqual(order, ['recognition', 'look'] * 4)                # on each picture the recognition is first

    def test_a_shadow_camera_never_looks(self):
        self.look(3, ('alice', 400, True)); self.look(3, self.GUARD)
        self.w.shadow = True
        self.w._still_here(None, [], self.clock + 5)
        self.assertEqual(self.looks, [])


for name in [name for name in dir(doors.DoorTests) if name.startswith('test_')]:
    setattr(StillHereTests, name, None)         # only the fixture is wanted


class LostFieldTests(suite.Exchange):
    def test_a_frigate_camera_without_a_frigate_address_gets_no_door(self):
        before = self.profiles.path.read_bytes()
        for host in (None, ''):
            self.profiles.door_frigate = lambda: host
            with self.assertRaises(ValueError):
                self.profiles.set_door_use('front', True)
        self.assertEqual(self.profiles.path.read_bytes(), before)
        self.profiles.add_direct_camera('yard', 'rtsp://192.168.1.5/ch1')
        self.profiles.set_door_use('yard', True)            # a camera with its own address needs none
        self.assertEqual(list(self.profiles.door_grants()), ['yard'])

    def test_a_stream_chosen_in_setup_needs_no_answer_from_frigate(self):
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='frigate_restream',
                             trust_local_video_network=True)
        data = json.loads(self.profiles.path.read_text()); data['front']['restream_alias'] = 'main'
        self.profiles.path.write_text(json.dumps(data))
        self.assigned()
        self.assertNotIn('stream', json.loads(self.profiles.path.read_text())['front'][DOOR_KEY])

    def test_an_address_that_is_none_is_damage(self):
        self.profiles.add_direct_camera('yard', 'rtsp://192.168.1.5/ch1')
        self.profiles.set_door_use('yard', True)
        good = self.profiles.path.read_text()
        for url in ('', None, 'rtsp://', 'http://192.168.1.5/ch1', '192.168.1.5/ch1'):
            with self.subTest(url=url):
                data = json.loads(good); data['yard']['direct_rtsp_url'] = url
                self.profiles.path.write_text(json.dumps(data))
                with self.assertRaises(OSError) as fault:
                    self.profiles.door_grants()
                self.assertEqual(fault.exception.camera, 'yard')


class PendingStreamTests(streams.StreamTests):
    def test_the_wait_for_frigate_is_written_down(self):
        self.offer(None)
        self.assigned()
        grant = lambda: json.loads(self.profiles.path.read_text())['front'][DOOR_KEY]
        self.assertIsNone(grant()['stream'])
        self.restarted()
        self.offer('front_main', 'front_main')
        self.source.wanted()
        self.assertEqual((grant()['stream'], self.state()), ('front_main', 'assigned'))


for name in [name for name in dir(streams.StreamTests) if name.startswith('test_')]:
    setattr(PendingStreamTests, name, None)


class ConflictTests(suite.Exchange):
    outdated = fixes.OutdatedPoolTests.outdated
    saved = streams.ConflictTests.saved

    def test_a_decision_the_disk_did_not_take_replaces_nothing(self):
        self.outdated(10)
        with patch('app.access1.atomic', side_effect=FULL), self.assertRaises(OSError):
            self.c.door_use('front', False)
        self.assertFalse(self.c._report_security_once())
        self.assertEqual((self.a.grants, self.c.not_ready()), ({'somebody': 'newer'}, 'door_pool_outdated'))
        self.c.door_use('front', True)
        self.assertTrue(self.c._report_security_once())
        self.assertEqual(list(self.a.grants), [self.front])

    def test_an_unsaved_refusal_is_written_once(self):
        with patch.object(Access1Integration, '_keep_conflict'):
            self.outdated(10)
        with patch('app.access1.atomic', side_effect=FULL), self.assertRaises(OSError):
            self.c._report_security_once()
        self.assertEqual((self.c.not_ready(), self.saved()), ('door_pool_outdated', None))
        self.profiles.update('front', min_face_px=40, role='entry', observation_source='direct_rtsp',
                             direct_rtsp_url='rtsp://192.168.1.9/ch1')      # changes our list
        with patch('app.access1.time.time', return_value=time.time() + 3600):
            self.assertFalse(self.c._report_security_once())
        self.assertEqual(self.a.grants, {'somebody': 'newer'})
        self.assertFalse(self.saved()['approved'])
        with patch('app.access1.atomic', wraps=atomic) as write:
            self.assertFalse(self.c._report_security_once())
        write.assert_not_called()

    def test_a_settled_refusal_the_disk_did_not_take_is_tried_again(self):
        self.outdated(10)
        self.c.door_use('front', False)
        self.c._pool()                                                  # this list is saved already
        with patch('app.access1.atomic', side_effect=FULL), self.assertRaises(OSError):
            self.c._report_security_once()
        self.assertIsNotNone(self.saved())
        self.assertTrue(self.c._report_security_once())
        self.assertEqual((self.saved(), self.c._conflict()), (None, None))


class RestoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.live = Site(self.base / 'live', 'Local', event='local')
        self.backup = build_backup_gz(Site(self.base / 'old', 'Dana', event='then').root)
        self.addCleanup(restore._waiting.clear)

    def connector(self):
        return Access1Integration(self.live.root, None)

    def test_door_requests_wait_until_the_restart(self):
        connector = self.connector()
        self.assertNotEqual(connector.not_ready(), 'restart_required')
        reload, during = self.live.gallery.reload, []
        self.live.gallery.reload = lambda: (during.append(connector.not_ready()), reload())
        self.live.restore(self.backup)
        self.assertEqual((during, connector.not_ready()), (['restart_required'], 'restart_required'))
        for merge in (False, True):
            with self.assertRaises(restore.Busy):
                self.live.restore(self.backup, merge)
        self.assertEqual((connector.not_ready(), self.live.names()), ('restart_required', ['Dana']))
        restore._waiting.clear()                                        # a new process
        self.assertFalse(restore.recover(self.live.root)); restore_audit(self.live.root)
        self.assertEqual(self.live.events(), ['then'])
        self.assertNotEqual(self.connector().not_ready(), 'restart_required')
        self.live.restore(self.backup)                                  # and now another one may start

    def test_nothing_waits_after_a_merge_a_refused_file_or_an_undone_restore(self):
        connector = self.connector()
        self.live.restore(self.backup, merge=True)
        for data in (b'no archive', archive({'system/x': b''})):
            with self.assertRaises(ValueError):
                self.live.restore(data)
        with patch.object(self.live.gallery, 'reload', side_effect=FULL), self.assertRaises(OSError):
            self.live.restore(self.backup)
        self.assertNotEqual(connector.not_ready(), 'restart_required')
        self.assertEqual(self.live.names(), ['Dana', 'Local'])

    def test_an_undo_that_fails_too_waits_for_the_restart(self):
        original, before = Path.unlink, self.live.state()
        with patch('app.webui.register_access1_routes'):
            client = TestClient(build_app({'faceid': {}}, Mock(), self.live.gallery,
                                          Mock(camera_profiles=self.live.profiles, access_control=None), self.live.root, STATIC))

        def stuck(path, *args, **kwargs):
            if path.name == restore.JOURNAL:
                raise FULL
            return original(path, *args, **kwargs)
        with patch.object(Path, 'unlink', stuck):
            answer = client.post('/api/restore', files={'file': ('b.tar.gz', self.backup)})
        self.assertEqual(answer.status_code, 500)
        self.assertIn('הפעילו מחדש', answer.json()['detail'])
        self.assertEqual(self.connector().not_ready(), 'restart_required')
        with self.assertRaises(ValueError):                             # the next start, or the next try
            self.live.restore(b'no archive')
        self.assertEqual(self.live.names(), ['Local'])
        self.assertNotEqual(self.connector().not_ready(), 'restart_required')
        after = self.live.state()
        self.assertEqual({name: after.get(name) for name in before if name.startswith('persons')},
                         {name: data for name, data in before.items() if name.startswith('persons')})

    def database(self, *statements):
        path = self.base / f'{len(list(self.base.iterdir()))}.db'
        with closing(sqlite3.connect(path)) as con:
            for statement in statements:
                con.execute(statement)
            con.commit()
        return path.read_bytes()

    def test_only_faceids_own_databases_are_taken(self):
        before = self.live.state()
        events = ('CREATE TABLE events (event_id TEXT PRIMARY KEY, camera TEXT NOT NULL, start_ts REAL, end_ts REAL, '
                  'status TEXT NOT NULL DEFAULT "processing", person TEXT, score REAL, margin REAL, confirmations INTEGER, created_ts REAL, updated_ts REAL)')
        observations = ('CREATE TABLE observations (id INTEGER PRIMARY KEY, event_id TEXT, attempt INTEGER, ts REAL, status TEXT)')
        for name, data in (('audit.db', self.database('CREATE TABLE unrelated (id INTEGER)')), ('audit.db', self.database(events)),
                           ('audit.db', self.database('CREATE TABLE events (event_id TEXT)', observations)),
                           ('access1-requests.db', self.database('CREATE TABLE access1_attempts (request_id TEXT)')),
                           ('access1-requests.db', self.database(events))):
            for merge in (False, True):
                with self.assertRaises(ValueError):
                    self.live.restore(archive({'persons': None, f'system/{name}': data}), merge)
        self.assertEqual(self.live.state(), before)
        first = self.database(events, observations)                     # as the first versions wrote it
        self.live.restore(archive({'persons': None, 'system/audit.db': first}))
        restore_audit(self.live.root)
        AuditStore(self.live.root / 'audit.db').start_event('new', 'front', 1e9)
        self.assertEqual(self.live.events(), ['new'])


if __name__ == '__main__':
    unittest.main()
