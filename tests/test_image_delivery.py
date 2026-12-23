"""Fast image routes preserve authorization and event existence checks."""
import asyncio
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import cv2
import numpy as np
from fastapi.testclient import TestClient
from fastapi import HTTPException
from app.audit import AuditStore
from app.gallery import Gallery
from app.webui import build_app
from app.access_control import AccessControl
from app.image_delivery import ImageDelivery

class ImageDeliveryTests(unittest.TestCase):
    def test_timeline_keeps_ties_repeats_and_privacy_across_cursor_and_day(self):
        for eid, ts, status in [('prev',9,'recognized'),('a',10,'recognized'),('b',11,'recognized'),
                                ('c',11,'ambiguous'),('d',11,'spoof_suspected'),
                                ('e',12,'liveness_unconfirmed'),('next',20,'recognized')]:
            self.audit.start_event(eid,'door',ts)
            self.audit.finalize(eid,status,person='Alex',score=.78,visit_event_id='a',
                                occurrence='arrival' if eid=='a' else 'presence_update')
        url='/api/activity?timeline=true&date_from=10&date_to=20'
        first=self.client.get(url+'&limit=3').json()
        self.assertTrue(first['more'])
        self.assertEqual([e['event_id'] for e in first['events']],['e','d','c'])
        self.assertEqual([e['blocked'] for e in first['events']],['liveness_unconfirmed','spoof_suspected',None])
        for row in first['events']:
            self.assertIsNone(row['person'])
            self.assertIsNone(row['score'])
        older=self.client.get(url+'&before_ts=11&before_id=c').json()
        self.assertEqual([e['event_id'] for e in older['events']],['b','a'])
        self.assertFalse(older['more'])
        self.assertEqual(self.client.get(url+'&person=Alex').json()['events'],older['events'])
        self.assertFalse(self.client.get(url+'&camera=office').json()['events'])
        self.audit.set_ground_truth('d','Bea','tester')
        fixed=self.client.get(url+'&person=Bea').json()['events'][0]
        self.assertIsNone(fixed['score'])
        self.assertEqual(fixed['blocked'],'spoof_suspected')
        for args in ('','&date_from=0&date_to=90001','&date_from=1&date_to=1',
                     '&date_from=1&date_to=3&before_ts=2','&date_from=1&date_to=3&offset=2'):
            self.assertEqual(self.client.get('/api/activity?timeline=true'+args).status_code,400)

    def test_timeline_denial_is_exact_and_admin_only(self):
        for eid in ('a','b'):
            self.audit.start_event(eid,'door',10)
            self.audit.finalize(eid,'recognized',person='Alex',score=.8,visit_event_id='a')
        read=Mock(return_value=[dict(face_event_id='a',state='denied',result='private')])
        self.processor.access1=SimpleNamespace(journal=SimpleNamespace(visit_attempts=read))
        role='viewer'
        @self.client.app.middleware('http')
        async def session(request,call_next):
            request.state.faceid_session={'role':role,'enforced':True}
            return await call_next(request)
        url='/api/activity?timeline=true&date_from=10&date_to=11'
        for role in ('viewer','operator'):
            self.assertNotIn('access_denied',self.client.get(url).text)
        read.assert_not_called()
        role='admin'
        response=self.client.get(url)
        self.assertNotIn('private',response.text)
        self.assertEqual({r['event_id']:r['blocked'] for r in response.json()['events']},
                         {'a':'access_denied','b':None})
        read.assert_called_once()
        read.return_value=[dict(face_event_id='a',state='relay_activated',
            result='{"status":"relay_activated","execution_confirmed":true,"door_open_confirmed":true,"reason":"private"}'),
            dict(face_event_id='b',state='relay_activated',result='{"status":"relay_activated","door_open_confirmed":true}')]
        response=self.client.get(url)
        self.assertNotIn('private',response.text)
        events={r['event_id']:r for r in response.json()['events']}
        self.assertTrue(events['a']['door_open_confirmed'])
        self.assertNotIn('door_open_confirmed',events['b'])

    def test_passage_profile_lookup_skips_all_person_statistics_and_coaching(self):
        self.gallery.persons = Mock(return_value={'alex': {'name':'Alex','count':2,'files':['private.jpg']}})
        with patch('app.webui.gallery_coach_report') as coach, patch.object(self.audit, 'person_statistics') as stats:
            response = self.client.get('/api/users?compact=true')
            self.assertEqual(response.json(), {'users':[{'name':'Alex','slug':'alex','count':2}]})
            coach.assert_not_called()
            stats.assert_not_called()

    def test_wall_uses_bounded_activity_without_proposing_identities(self):
        self.audit.start_event('visible', 'door', 2)
        self.audit.finalize('visible', 'ambiguous', person='Alex', score=.55)
        self.processor.cameras = {'door', 'front'}
        response = self.client.get('/api/activity?wall=true&status=unknown')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('Alex', response.text)
        self.assertEqual(response.json()['cameras'], ['door', 'front'])
        self.assertEqual(response.json()['events'][0]['event_id'], 'visible')
        self.assertNotIn('scenarios', response.json())
        self.assertEqual(self.client.get('/api/activity?wall=true&status=processing').status_code, 400)

    def test_person_passages_separate_returns_before_paging_and_keep_short_splits_together(self):
        for eid, ts in [('a', 10), ('b', 13), ('c', 14), ('d', 21), ('e', 39), ('f', 39)]:
            self.audit.start_event(eid, 'door', ts)
            self.audit.finalize(eid, 'recognized', person='Alex', score=.78,
                                occurrence='arrival' if eid=='a' else 'presence_update', visit_event_id='a')
        url = '/api/activity?wall=true&status=recognized&person=Alex'
        def ids(path):
            return [row['event_id'] for row in self.client.get(path).json()['events']]
        separate = url + '&include_presence_updates=true'
        self.assertEqual(ids(url), ['f'])
        self.assertEqual(ids(separate), ['f', 'd', 'c'])
        self.assertEqual(ids(separate + '&date_to=13'), ['b'])
        self.assertEqual(ids(separate + '&limit=1&offset=1'), ['d'])
        self.assertTrue(self.client.get(separate + '&limit=2').json()['more'])
        self.assertEqual(ids('/api/activity?wall=true&include_presence_updates=true'), ['f'])
        self.assertEqual(len(ids('/api/activity?include_presence_updates=true')), 6)
        self.audit.set_ground_truth('d', 'Sam')
        self.assertEqual(ids(separate), ['f', 'c'])
        corrected = self.client.get(separate.replace('Alex', 'Sam')).json()['events']
        self.assertEqual([(r['event_id'],r['score']) for r in corrected], [('d', None)])

    def test_native_overlap_across_visit_ids_is_grouped_only_in_person_history(self):
        for eid, camera, start, end in [
            ('native-a', 'Axis', 10., 17.2), ('native-b', 'Axis', 17., 26.),
            ('native-c', 'Axis', 26.1, 31.), ('native-d', 'Face', 29., 33.),
            ('frigate-e', 'Face', 30., 34.),
        ]:
            self.audit.start_event(eid, camera, start)
            self.audit.finalize(eid, 'recognized', person='Alex', end_ts=end,
                                occurrence='arrival', visit_event_id=eid)
        url = '/api/activity?wall=true&status=recognized&person=Alex'
        def ids(suffix=''):
            return [r['event_id'] for r in self.client.get(url + suffix).json()['events']]
        self.assertEqual(len(ids()), 5)
        separate = '&include_presence_updates=true'
        self.assertEqual(ids(separate), ['frigate-e', 'native-d', 'native-c', 'native-b'])
        self.assertEqual(ids(separate + '&date_to=16'), ['native-a'])
        self.assertEqual(ids(separate + '&limit=2&offset=2'), ['native-c', 'native-b'])
        self.assertEqual(len(self.client.get('/api/activity?include_presence_updates=true').json()['events']), 5)
        self.audit.set_ground_truth('native-b', 'Sam')
        self.assertEqual(ids(separate)[-1], 'native-a')

    def test_person_history_merges_overlaps_but_preserves_a_return_after_exit(self):
        for eid, start, end in [('first', 10, 15.2), ('split', 13.6, 17.4),
                                ('return', 18, 40), ('inside', 24, 25), ('last', 34, 36)]:
            self.audit.start_event(eid, 'door', start)
            self.audit.finalize(eid, 'recognized', person='Alex', score=.78, end_ts=end,
                                occurrence='arrival' if eid=='first' else 'presence_update', visit_event_id='first')
        url = '/api/activity?wall=true&status=recognized&person=Alex&include_presence_updates=true'
        def ids(suffix=''):
            return [r['event_id'] for r in self.client.get(url + suffix).json()['events']]
        self.assertEqual(ids(), ['last', 'split'])
        self.assertEqual(ids('&date_to=12'), ['first'])
        self.assertEqual(ids('&limit=1&offset=1'), ['split'])
        self.audit.set_ground_truth('return', '__unknown__')
        self.assertEqual(ids(), ['last', 'inside', 'split'])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.audit = AuditStore(self.root / 'audit.db')
        self.gallery = Gallery(self.root)
        self.processor = SimpleNamespace(audit=self.audit, set_sub_label=False,
            frigate=SimpleNamespace(snapshot=Mock(side_effect=AssertionError('No upstream fetch for cached evidence'))))
        self.client = TestClient(build_app({'faceid': {}, 'frigate': {'url': ''}}, SimpleNamespace(),
            self.gallery, self.processor, self.root, self.root))

    def test_cached_image_does_not_load_observation_history(self):
        self.audit.start_event('cached', 'door', 1)
        self.audit.save_evidence('cached', np.zeros((80,80,3), dtype=np.uint8))
        self.audit.event_detail = Mock(side_effect=AssertionError('Thumbnail must not expand event history'))
        response = self.client.get('/api/activity/cached/image')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b'\xff\xd8'))
        self.assertIn('private', response.headers['cache-control'])
        self.audit.event_detail.assert_not_called()

    def test_orphan_image_cannot_bypass_deleted_event_check(self):
        self.audit.save_evidence('orphan', np.zeros((80,80,3), dtype=np.uint8))
        self.assertEqual(self.client.get('/api/activity/orphan/image').status_code, 404)

    def test_gallery_images_are_private_cached_and_path_traversal_still_fails(self):
        slug = self.gallery.create_person('Example')
        vector = np.zeros(512, dtype=np.float32); vector[0] = 1
        self.gallery.add_face(slug, np.zeros((80,80,3), dtype=np.uint8), vector)
        filename = self.gallery.persons()[slug]['files'][0]
        response = self.client.get(f'/media/persons/{slug}/{filename}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['cache-control'], 'private, max-age=300')
        self.assertEqual(self.client.get('/media/persons/%2e%2e/audit.db').status_code, 404)

    def test_thumbnail_reduces_dimensions_and_bytes_without_changing_original(self):
        self.audit.start_event('large', 'door', 1)
        original = self.audit.save_evidence('large', np.random.default_rng(7).integers(
            0, 256, (720, 900, 3), dtype=np.uint8)).read_bytes()
        response = self.client.get('/api/activity/large/image?thumbnail=true')
        self.assertEqual(response.status_code, 200)
        decoded = cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(decoded.shape[:2], (128, 160))
        tile = self.client.get('/api/activity/large/image?thumbnail=true&tile=true')
        self.assertEqual(cv2.imdecode(np.frombuffer(tile.content, np.uint8), cv2.IMREAD_COLOR).shape[:2],
                         (384, 480))
        self.assertEqual(self.client.get('/api/activity/large/image?thumbnail=true').content,
                         response.content)
        self.assertLess(len(response.content), len(original) / 5)
        self.assertEqual(self.client.get('/api/activity/large/image').content, original)
        self.assertEqual(self.audit.evidence_path('large').read_bytes(), original)

    def test_thumbnail_does_not_upscale_small_evidence(self):
        self.audit.start_event('small', 'door', 1)
        original = self.audit.save_evidence('small', np.zeros((60, 80, 3), dtype=np.uint8)).read_bytes()
        response = self.client.get('/api/activity/small/image?thumbnail=true')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR).shape[:2], (60, 80))
        self.assertEqual(response.content, original)

    def test_thumbnail_reuses_derivative_until_native_evidence_is_replaced(self):
        self.audit.start_event('faceid-native', 'door', 1)
        self.audit.save_evidence('faceid-native', np.zeros((720, 900, 3), dtype=np.uint8))
        with patch('cv2.resize', wraps=cv2.resize) as resize:
            first = self.client.get('/api/activity/faceid-native/image?thumbnail=true')
            second = self.client.get('/api/activity/faceid-native/image?thumbnail=true')
            self.assertEqual(first.content, second.content)
            self.assertEqual(resize.call_count, 1)
            self.audit.save_evidence('faceid-native', np.full((720, 900, 3), 255, dtype=np.uint8))
            changed = self.client.get('/api/activity/faceid-native/image?thumbnail=true')
            self.assertEqual(resize.call_count, 2)
        self.assertNotEqual(changed.content, first.content)
        self.assertGreater(cv2.imdecode(np.frombuffer(changed.content, np.uint8), cv2.IMREAD_COLOR).mean(), 250)
        self.assertEqual(changed.headers['cache-control'], 'private, no-cache')

    def test_cached_thumbnail_does_not_bypass_deleted_event(self):
        self.audit.start_event('deleted', 'door', 1)
        self.audit.finalize('deleted', 'recognized', person='Example')
        self.audit.save_evidence('deleted', np.zeros((720, 900, 3), dtype=np.uint8))
        self.assertEqual(self.client.get('/api/activity/deleted/image?thumbnail=true').status_code, 200)
        self.audit.delete_person_history('Example')
        self.assertEqual(self.client.get('/api/activity/deleted/image?thumbnail=true').status_code, 404)

    def test_thumbnail_preserves_basic_auth_and_enforced_role_no_store(self):
        self.audit.start_event('private', 'door', 1)
        self.audit.save_evidence('private', np.zeros((720, 900, 3), dtype=np.uint8))
        session = {'role': 'admin', 'enforced': True}
        self.processor.access_control = SimpleNamespace(session=lambda _: session, allowed=AccessControl.allowed)
        app = build_app({'faceid': {'auth': {'user': 'reviewer', 'password': 'secret'}}, 'frigate': {'url': ''}},
                        SimpleNamespace(), self.gallery, self.processor, self.root, self.root)
        with TestClient(app) as client:
            url = '/api/activity/private/image?thumbnail=true'
            self.assertEqual(client.get(url).status_code, 401)
            response = client.get(url, auth=('reviewer', 'secret'))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
            session['role'] = 'unassigned'
            self.assertEqual(client.get(url, auth=('reviewer', 'secret')).status_code, 403)

    def test_concurrent_missing_image_requests_fetch_upstream_once(self):
        self.audit.start_event('missing', 'door', 1)
        entered, release, second_checked, duplicate = (threading.Event() for _ in range(4))
        def snapshot(*args, **kwargs):
            if entered.is_set():
                duplicate.set()
            entered.set()
            self.assertTrue(release.wait(3))
            return np.zeros((720, 900, 3), dtype=np.uint8)
        self.processor.frigate.snapshot = Mock(side_effect=snapshot)
        exists = self.audit.event_exists
        calls = 0
        check_lock = threading.Lock()
        def checked(event_id):
            nonlocal calls
            with check_lock:
                calls += 1
                if calls == 2:
                    second_checked.set()
            return exists(event_id)
        self.audit.event_exists = checked
        with self.client as client, ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(client.get, '/api/activity/missing/image?thumbnail=true')
            self.assertTrue(entered.wait(2))
            second = pool.submit(client.get, '/api/activity/missing/image')
            try:
                self.assertTrue(second_checked.wait(2))
                duplicate.wait(.2)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=3).status_code, 200)
            self.assertEqual(second.result(timeout=3).status_code, 200)
        self.processor.frigate.snapshot.assert_called_once_with('missing', crop=True)

    def test_slow_missing_images_do_not_block_cached_image_delivery(self):
        self.audit.start_event('cached', 'door', 1)
        self.audit.save_evidence('cached', np.zeros((80, 80, 3), dtype=np.uint8))
        for number in range(40):
            self.audit.start_event(f'missing-{number}', 'door', 1)
        release, checked_all = threading.Event(), threading.Event()
        checks, check_lock = set(), threading.Lock()
        exists = self.audit.event_exists
        def checked(event_id):
            if event_id.startswith('missing-'):
                with check_lock:
                    checks.add(event_id)
                    if len(checks) == 40:
                        checked_all.set()
            return exists(event_id)
        self.audit.event_exists = checked
        def snapshot(*args, **kwargs):
            release.wait(5)
            return None
        self.processor.frigate.snapshot = Mock(side_effect=snapshot)
        with self.client as client, ThreadPoolExecutor(max_workers=41) as pool:
            misses = [pool.submit(client.get, f'/api/activity/missing-{number}/image') for number in range(40)]
            try:
                self.assertTrue(checked_all.wait(3))
                response = pool.submit(client.get, '/api/activity/cached/image').result(timeout=1)
                self.assertEqual(response.status_code, 200)
                self.assertLessEqual(self.processor.frigate.snapshot.call_count, 4)
            finally:
                release.set()
            for request in misses:
                self.assertEqual(request.result(timeout=3).status_code, 404)

    def test_thumbnail_cache_is_bounded_by_entries_and_bytes(self):
        paths = [self.audit.save_evidence(event_id, np.zeros((720, 900, 3), dtype=np.uint8))
                 for event_id in ('first', 'second')]
        for limits in ({'max_thumbnails': 1}, {'max_thumbnail_bytes': 1024}):
            with self.subTest(limits=limits):
                delivery = ImageDelivery(**limits)
                try:
                    with patch('cv2.resize', wraps=cv2.resize) as resize:
                        first = delivery.thumbnail(paths[0])
                        delivery.thumbnail(paths[1])
                        self.assertEqual(delivery.thumbnail(paths[0]), first)
                        self.assertEqual(resize.call_count, 3)
                finally:
                    asyncio.run(delivery.close())


class ImageFetchAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.audit = AuditStore(Path(self.tmp.name) / 'audit.db')
        self.delivery = ImageDelivery(max_fetches=1, max_pending=2)
        self.release = threading.Event()

    async def asyncTearDown(self):
        self.release.set()
        await self.delivery.close()
        self.tmp.cleanup()

    async def test_pending_fetches_are_bounded_and_busy_is_retryable(self):
        entered = threading.Event()
        def snapshot(*args, **kwargs):
            entered.set()
            self.release.wait(3)
            return None
        frigate = SimpleNamespace(snapshot=Mock(side_effect=snapshot))
        first = asyncio.create_task(self.delivery.evidence(self.audit, frigate, 'first'))
        self.assertTrue(await asyncio.to_thread(entered.wait, 1))
        second = asyncio.create_task(self.delivery.evidence(self.audit, frigate, 'second'))
        async def wait_for_admission():
            while len(self.delivery._pending) < 2:
                await asyncio.sleep(0)
        await asyncio.wait_for(wait_for_admission(), 1)
        try:
            with self.assertRaises(HTTPException) as busy:
                await self.delivery.evidence(self.audit, frigate, 'third')
            self.assertEqual(busy.exception.status_code, 503)
            self.assertEqual(busy.exception.headers['Retry-After'], '2')
            self.assertEqual(frigate.snapshot.call_count, 1)
        finally:
            self.release.set()
            await asyncio.gather(first, second)
        self.assertIsNone(await self.delivery.evidence(self.audit, frigate, 'third'))
        self.assertEqual(frigate.snapshot.call_count, 3)

    async def test_disconnected_waiter_does_not_cancel_shared_fetch_and_failure_is_cleaned_up(self):
        entered = threading.Event()
        def failed_snapshot(*args, **kwargs):
            entered.set()
            self.release.wait(3)
            raise RuntimeError('upstream failed')
        frigate = SimpleNamespace(snapshot=Mock(side_effect=failed_snapshot))
        first = asyncio.create_task(self.delivery.evidence(self.audit, frigate, 'same'))
        self.assertTrue(await asyncio.to_thread(entered.wait, 1))
        joined = asyncio.Event()
        shield = asyncio.shield
        def observe_waiter(task):
            joined.set()
            return shield(task)
        with patch('app.image_delivery.asyncio.shield', side_effect=observe_waiter):
            second = asyncio.create_task(self.delivery.evidence(self.audit, frigate, 'same'))
            await asyncio.wait_for(joined.wait(), 1)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.release.set()
        with self.assertRaisesRegex(RuntimeError, 'upstream failed'):
            await second
        frigate.snapshot.assert_called_once()
        frigate.snapshot.side_effect = None
        frigate.snapshot.return_value = None
        self.assertIsNone(await self.delivery.evidence(self.audit, frigate, 'same'))
        self.assertEqual(frigate.snapshot.call_count, 2)
