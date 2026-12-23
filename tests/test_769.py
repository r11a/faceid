"""7.6.9: after the door request the event gets the clearest picture of the same person.
7.6.10: beside the picture of the recognition."""
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from app.audit import AuditStore
from app.quality import picture_rank
import test_767 as loop
import test_768 as minutes
import test_image_delivery as delivery


class PictureTests(loop.DoorCamera, unittest.TestCase):
    """The real trigger, observer, decision and history; `clear` is how clear the next pictures are."""
    _base = minutes.DoorTests
    WHO, ALICE, POSTER = _base.WHO, _base.ALICE, _base.POSTER
    save, recognize, look = staticmethod(_base.save), _base.recognize, _base.look

    def setUp(self):
        self._base.setUp(self)
        self.m._quality = lambda *args: minutes.CLEAR
        self.p.audit = self.audit = AuditStore(self.root / 'events.db')
        self.clear, self.swaps = 1.0, []
        for module in ('native_source', 'stream_observation'):
            patcher = patch(f'app.{module}.picture_rank', lambda *args: self.clear)
            patcher.start(); self.addCleanup(patcher.stop)
        better = self.audit.save_better_picture
        self.audit.save_better_picture = lambda eid, image, taken: (self.swaps.append(eid), better(eid, image, taken))

    def visit(self):
        """Alice comes in and is asked for; returns her event."""
        self.assertEqual(self.look(2, self.ALICE), ['alice'])
        return self.w.active

    def taken(self, eid, better=False):
        """The number of the picture that is saved for this event (its green value)."""
        path = self.audit.better_picture_path(eid) if better else self.audit.evidence_path(eid)
        return round(float(cv2.imread(str(path))[..., 1].mean())) if path.exists() else None

    def version(self, eid):
        with self.audit._connection() as con:
            return con.execute('SELECT updated_ts FROM events WHERE event_id=?', (eid,)).fetchone()[0]

    def test_a_closer_look_is_kept_beside_the_picture_once_after_they_left(self):
        eid = self.visit()
        first, version = self.taken(eid), self.version(eid)
        self.assertLessEqual(first, 8)
        self.clear = 3.0
        self.look(1, self.ALICE)
        closest = range(self.sequence - 3, self.sequence + 1)
        self.clear = 2.0
        self.look(2, self.ALICE)
        self.assertEqual((self.taken(eid, True), self.swaps), (None, []))   # still there
        self.look(2.5)
        self.assertIn(self.taken(eid, True), closest)
        self.assertEqual(self.taken(eid), first)                        # the recognition keeps its own
        event = self.audit.event_detail(eid)['event']
        self.assertGreater(event['better_picture_ts'], event['picture_ts'] + 1)
        self.assertAlmostEqual(event['picture_ts'], event['start_ts'], delta=1.1)
        self.assertEqual(self.swaps, [eid])
        self.assertGreater(self.version(eid), version)                  # the pages load it again

    def test_a_picture_that_is_not_clearer_changes_nothing(self):
        eid = self.visit()
        first = self.taken(eid)
        self.look(4, self.ALICE); self.look(3)
        self.assertEqual((self.taken(eid), self.taken(eid, True), self.swaps), (first, None, []))

    def test_somebody_who_stays_gets_it_after_ten_looks_and_never_again(self):
        eid = self.visit()
        self.clear = 3.0
        self.look(12, self.ALICE)
        self.assertEqual(self.swaps, [eid])
        self.clear = 9.0
        self.look(60, self.ALICE); self.look(3)
        self.assertEqual(self.swaps, [eid])

    def test_only_a_picture_that_surely_shows_them_counts(self):
        for name, score in (('alice', .46), ('bob', .9), ('stranger', .2)):
            with self.subTest(name=name, score=score):
                self.look(12)
                self.clear, self.swaps[:] = 1.0, []
                eid = self.visit()
                first = self.taken(eid)
                self.clear = 3.0
                self.gallery.match_candidates.side_effect = lambda vector, limit: [
                    (name, name.title(), score), ('other', 'Other', .1)]
                self.look(3, (name, 110, True))
                self.gallery.match_candidates.side_effect = self.recognize
                self.look(3)
                self.assertEqual(self.taken(eid), first)
                self.assertNotIn(eid, self.swaps)

    def test_nothing_is_looked_at_before_the_door_request(self):
        asked = []
        real = self.m.picture
        self.m.picture = lambda *args: (asked.append(len(self.requests)), real(*args))[1]
        self.look(6, self.ALICE, self.POSTER)
        self.assertEqual(self.requests, ['alice'])
        self.assertTrue(asked)
        self.assertNotIn(0, asked)

    def test_a_deleted_event_gets_no_picture_back(self):
        for gone in ('picture', 'event'):
            with self.subTest(gone=gone):
                self.look(12)
                self.clear = 1.0
                eid = self.visit()
                self.clear = 3.0
                self.look(2, self.ALICE)
                if gone == 'picture':
                    self.audit.evidence_path(eid).unlink()
                else:
                    with self.audit._connection() as con:
                        con.execute('DELETE FROM observations WHERE event_id=?', (eid,))
                        con.execute('DELETE FROM events WHERE event_id=?', (eid,))
                self.look(3)
                self.assertIn(eid, self.swaps)
                self.assertFalse(self.audit.better_picture_path(eid).exists())

    def test_an_event_that_is_already_closed_still_gets_it(self):
        eid = self.visit()
        self.clear = 3.0
        self.look(2, self.ALICE)
        self.p.events.pop(eid)
        self.w.end('stream_unavailable', self.clock)
        self.assertGreater(self.taken(eid, True), self.taken(eid))


class DeliveryTests(unittest.TestCase):
    _base = delivery.ImageDeliveryTests
    setUp = _base.setUp

    def test_the_browser_asks_again_for_a_picture_that_may_be_replaced(self):
        for eid, caching in (('native-door-1', 'private, no-cache'), ('frigate-1', 'private, max-age=86400')):
            self.audit.start_event(eid, 'door', 1)
            self.audit.save_evidence(eid, np.zeros((60, 80, 3), np.uint8))
            for size in ('', '?thumbnail=true'):
                response = self.client.get(f'/api/activity/{eid}/image{size}')
                self.assertEqual((response.status_code, response.headers['cache-control']), (200, caching))

    def test_the_clearer_picture_is_shown_and_the_original_stays_available(self):
        self.audit.start_event('native-door-1', 'door', 1)
        self.audit.save_evidence('native-door-1', np.zeros((60, 80, 3), np.uint8))
        url = '/api/activity/native-door-1/image'
        original = self.client.get(url).content
        self.audit.save_better_picture('native-door-1', np.full((90, 120, 3), 200, np.uint8), 2.0)
        self.assertNotEqual(self.client.get(url).content, original)
        self.assertEqual(self.client.get(url + '?original=true').content, original)
        self.assertNotEqual(self.client.get(url + '?thumbnail=true').content,
                            self.client.get(url + '?thumbnail=true&original=true').content)

    def test_both_pictures_are_removed_together(self):
        for how in ('person', 'limit', 'age'):
            with self.subTest(how=how):
                eid = f'native-{how}'
                self.audit.start_event(eid, 'door', 1)
                self.audit.save_evidence(eid, np.zeros((60, 80, 3), np.uint8))
                self.audit.finalize(eid, 'recognized', person='Alice')
                self.audit.save_better_picture(eid, np.zeros((90, 120, 3), np.uint8), 2.0)
                paths = self.audit.evidence_path(eid), self.audit.better_picture_path(eid)
                self.assertTrue(all(path.exists() for path in paths))
                if how == 'person':
                    self.audit.delete_person_history('Alice')
                elif how == 'limit':
                    self.audit.prune_evidence(30, 14, 0, 0)
                else:
                    with self.audit._connection() as con:
                        con.execute('UPDATE events SET updated_ts=1 WHERE event_id=?', (eid,))
                    self.audit.prune_evidence(30, 14)
                self.assertFalse(any(path.exists() for path in paths))


class RankTests(unittest.TestCase):
    def test_clipped_highlights_and_shadows_do_not_win_on_edges_alone(self):
        values = np.random.default_rng(5).integers(0, 2, (120, 120, 3), np.uint8) * 50
        values[:] = values[:, :, :1]
        clear = picture_rank(values + 100, 1)
        for offset in (0, 205):
            self.assertLess(picture_rank(values + offset, 1), clear)

    def test_small_smeared_and_turned_faces_rank_lower(self):
        scene = cv2.GaussianBlur(np.random.default_rng(3).integers(0, 255, (240, 240, 3), np.uint8), (0, 0), 1.6)

        def rank(px, smear=1, frontal=.9):
            image = cv2.resize(scene, (px, px), interpolation=cv2.INTER_AREA)
            image = cv2.filter2D(image, -1, np.full((1, smear), 1 / smear))
            return picture_rank(image, frontal)
        clear = rank(120)
        for worse in (rank(60), rank(120, smear=9), rank(120, frontal=.4)):
            self.assertLess(worse, .8 * clear)
        self.assertEqual(picture_rank(scene[:0], 1), 0.0)


if __name__ == '__main__':
    unittest.main()
