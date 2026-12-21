"""7.6.21: when a failed restore is undone on the disk but the people cannot be read again, nothing
may use or save what is still in memory until FaceID restarts."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app import restore
from app.access1 import Access1Integration
from app.backup_util import build_backup_gz
from app.bot_enrollment import BotEnrollment
from app.gallery import Gallery, Outdated
from app.main import restore_audit
from app.webui import build_app
from test_7619 import IMAGE, STATIC, Site, vector

FULL = OSError(28, 'No space left on device')


class RestoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.addCleanup(restore._waiting.clear)
        self.base = Path(folder.name).resolve()
        self.live = Site(self.base / 'live', 'Local', event='local')
        for number in (11, 12, 13):
            self.live.gallery.add_face('local', IMAGE + number, vector(number))
        self.other = Site(self.base / 'old', 'Local', 'Dana', event='then')
        self.backup = build_backup_gz(self.other.root)
        self.before = self.people()

    def people(self):
        return {name: data for name, data in self.live.state().items() if name.startswith('persons')}

    def waits(self):
        return Access1Integration(self.live.root, None).not_ready() == 'restart_required'

    def failing(self, *reloads, markers=1):
        """The given reads of the people fail, and so do the first removals of the marker."""
        reload, unlink, calls, left = self.live.gallery.reload, Path.unlink, [], [markers]

        def read():
            calls.append(1)
            if len(calls) in reloads:
                raise FULL
            reload()

        def remove(path, *args, **kwargs):
            if path.name == restore.JOURNAL and left[0]:
                left[0] -= 1
                raise FULL
            return unlink(path, *args, **kwargs)
        both = patch.object(self.live.gallery, 'reload', read), patch.object(Path, 'unlink', remove)
        for one in both:
            one.start()
            self.addCleanup(one.stop)
        return lambda: [one.stop() for one in both]

    def restart(self):
        restore._waiting.clear()
        restore.recover(self.live.root)
        restore_audit(self.live.root)
        self.live.gallery = Gallery(self.live.root)

    def assert_blocked(self):
        self.assertTrue(self.waits())
        for merge in (False, True):
            with self.assertRaises(restore.Busy):
                self.live.restore(self.backup, merge)
        self.assertTrue(self.waits())
        with self.assertRaises(Outdated):
            self.live.gallery.add_face('local', IMAGE, vector(20))
        self.assertEqual(self.people(), self.before)

    def assert_recovered(self):
        self.restart()
        self.assertFalse(self.waits())
        self.assertEqual((self.live.names(), self.live.events(), self.people()), (['Local'], ['local'], self.before))
        self.live.gallery.add_face('local', IMAGE + 20, vector(20))
        self.assertEqual(len(Gallery(self.live.root).embeddings('local')), 5)
        self.live.restore(self.backup)
        self.restart()
        self.assertEqual((self.live.names(), self.live.events()), (['Dana', 'Local'], ['then']))

    def test_a_double_failure_blocks_until_the_restart(self):
        for merge in (False, True):
            with self.subTest(merge=merge):
                stop = self.failing(2)
                with self.assertRaises(OSError):
                    self.live.restore(self.backup, merge)
                stop()
                self.assertEqual(self.live.names(), ['Dana', 'Local'])      # the backup's, in memory only
                self.assertFalse((self.live.root / restore.JOURNAL).exists())
                self.assert_blocked()
                self.restart()
                self.assertFalse(self.waits())
        self.assert_recovered()

    def test_requests_wait_already_while_a_merge_is_undone(self):
        self.failing()
        recover, during = restore.recover, []
        with patch.object(restore, 'recover', lambda folder: (during.append(self.waits()), recover(folder))[1]), \
                self.assertRaises(OSError):
            self.live.restore(self.backup, merge=True)
        self.assertEqual((during, self.waits()), ([False, True], False))

    def test_a_later_undo_that_cannot_read_the_people_blocks_too(self):
        stop = self.failing(2, markers=2)
        with self.assertRaises(OSError):
            self.live.restore(self.backup)
        self.assertTrue((self.live.root / restore.JOURNAL).exists())
        with self.assertRaises(Outdated):                                   # these files still go back
            self.live.gallery.add_face('local', IMAGE, vector(20))
        with self.assertRaises(OSError):
            self.live.restore(self.backup)
        stop()
        self.assertFalse((self.live.root / restore.JOURNAL).exists())
        self.assert_blocked()
        self.assert_recovered()

    def test_a_later_undo_that_works_releases(self):
        stop = self.failing(markers=2)
        with self.assertRaises(OSError):
            self.live.restore(self.backup)
        stop()
        self.assertTrue(self.waits())
        with self.assertRaises(ValueError):
            self.live.restore(b'no archive')
        self.assertFalse(self.waits())
        self.assertEqual((self.live.names(), self.people()), (['Local'], self.before))
        self.live.gallery.add_face('local', IMAGE, vector(20))

    def test_one_failure_is_undone_and_blocks_nothing(self):
        for reloads, markers in (((1,), 0), ((), 1)):
            with self.subTest(reloads=reloads):
                stop = self.failing(*reloads, markers=markers)
                with self.assertRaises(OSError):
                    self.live.restore(self.backup)
                stop()
                self.assertEqual((self.live.names(), self.people(), self.waits()), (['Local'], self.before, False))
                self.live.gallery.refuse_if_outdated()

    def test_reading_the_people_changes_nothing_when_it_fails(self):
        (self.other.root / 'ignored' / 'i1.json').write_text(json.dumps({'embedding': vector(5).tolist()}))     # no group yet
        with patch('app.gallery.Gallery._rewrite_ignored_meta', side_effect=[None, FULL]), self.assertRaises(OSError):
            self.live.restore(build_backup_gz(self.other.root))
        self.assertEqual((self.live.names(), self.live.gallery._ign_ids, self.waits()), (['Local'], [], False))

    def test_no_change_to_a_person_is_taken(self):
        gallery, name = self.live.gallery, self.live.gallery.persons()['local']['files'][0]
        gallery.set_aside_face('local', name, 'test')
        before, kept = self.people(), gallery.persons()
        active, unknown = kept['local']['files'][0], gallery.save_unknown(IMAGE, vector(30), {'camera': 'front'})
        gallery.outdated = True
        for change in (lambda: gallery.create_person('New'), lambda: gallery.add_face('local', IMAGE, vector(20)),
                       lambda: gallery.rename_person('local', 'Other'), lambda: gallery.set_favorite('local', True),
                       lambda: gallery.set_alert_policy('local', watchlist='black'), lambda: gallery.delete_face('local', active),
                       lambda: gallery.set_aside_face('local', active, 'x'), lambda: gallery.unassign_face('local', active),
                       lambda: gallery.restore_trimmed('local', name), lambda: gallery.delete_trimmed('local', name),
                       lambda: gallery.clear_trimmed('local'), lambda: gallery.ignore_person('local'),
                       lambda: gallery.delete_person('local'), lambda: gallery.enroll_unknown('u1', 'local')):
            with self.assertRaises(Outdated):
                change()
        self.assertEqual((self.people(), gallery.persons()), (before, kept))
        gallery.save_unknown(IMAGE + 1, vector(31), {'camera': 'front'})    # the review queue goes on
        self.assertIsNotNone(gallery.match(vector(0)))

    def test_the_pages_and_the_bot_say_that_a_restart_is_needed(self):
        with patch('app.webui.register_access1_routes'):
            client = TestClient(build_app({'faceid': {}}, Mock(), self.live.gallery,
                                          Mock(camera_profiles=self.live.profiles, access_control=None), self.live.root, STATIC))
        stop = self.failing(2)
        answer = client.post('/api/restore', files={'file': ('b.tar.gz', self.backup)})
        stop()
        self.assertEqual(answer.status_code, 500)
        self.assertIn('הפעילו מחדש', answer.json()['detail'])
        for answer in (client.post('/api/restore', files={'file': ('b.tar.gz', self.backup)}),
                       client.post('/api/persons', json={'name': 'New'}), client.delete('/api/persons/local')):
            self.assertEqual(answer.status_code, 409)
            self.assertIn('הפעילו מחדש', answer.json()['detail'])
        bot = BotEnrollment.__new__(BotEnrollment)
        bot.gallery, bot.work, bot.cameras, bot.processor = self.live.gallery, self.base, lambda: [], Mock()
        with self.assertRaises(Outdated):
            bot._commit({'id': 'a', 'kind': 'person', 'name': 'New', 'cameras': [], 'permission_request': ''})
        self.assertEqual(self.people(), self.before)


if __name__ == '__main__':
    unittest.main()
