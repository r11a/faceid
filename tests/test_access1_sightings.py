"""Paired, read-only path search with real audit records and the recognition pipeline."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from app.access1 import Access1Integration
from app.access1_sightings import micros
from app.audit import AuditStore


class Queries(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'FACEID_EDITION': 'standalone','FACEID_RECORDER':'frigate'})
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.audit = AuditStore(Path(tmp.name) / 'audit.db')
        self.peer = Access1Integration(tmp.name, self.audit, options={
            'enabled': True, 'paired': True, 'directory_token': 'x' * 40})
        self.peer.transport = Mock()
        self.instance = self.peer.config['instance_id']
        self.person, self.a, self.b = (str(uuid4()) for _ in range(3))
        processor = self.peer.processor = Mock()
        processor.frigate.base = 'https://frigate.local'
        self.peer.config['cameras'] = {'a':self.a, 'b':self.b}
        processor.camera_enabled.return_value = True
        processor.camera_profiles.direct_directory.return_value = {}
        processor.camera_profiles.sighting_registrations.return_value = {}
        self.peer._frigate_camera_names = Mock(return_value={'a':{}, 'b':{}})
        self.peer.config['direct_cameras'] = []
        self.client = TestClient(self.peer.directory_app())
        self.now = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
        self.request = dict(person_id=self.person, camera_ids=[self.a, self.b],
                            start_utc=self.now.isoformat(), end_utc=(self.now + timedelta(days=1)).isoformat())

    def record(self, eid, cam, when=0, *, status='recognized', occurrence='arrival',
               stable=True, person=None, instance=None):
        at = self.now + timedelta(microseconds=when)
        self.audit.start_event(eid, 'camera-label', at.timestamp())
        identity = (instance or self.instance, person or self.person, cam, micros(at), 0) if stable else None
        self.audit.finalize(eid, status, person='Alice', occurrence=occurrence, sighting=identity)

    def fetch(self, headers=None, **values):
        return self.client.post('/access1/v1/sightings', json={**self.request, **values},
                                headers={'Authorization': 'Bearer '+'x'*40} if headers is None else headers)

    def test_stable_tied_cursor_and_per_camera_floor_before_limit(self):
        self.record('before-a', self.a, -1)
        self.record('A', self.a)
        self.record('excluded-by-mapping', self.b)
        self.record('ab/א', self.a)
        self.record('é', self.a)
        self.record('later', self.b, 1)
        self.record('tomorrow', self.a, 86400_000_000)
        since = {self.b:(self.now + timedelta(microseconds=1)).isoformat()}
        found = []
        after = None
        for expected_more in (True, True, True, False):
            res = self.fetch(since_by_camera=since, after=after, limit=1)
            self.assertEqual(res.status_code, 200, res.text)
            payload = res.json()
            self.assertEqual(set(payload), {'instance_id', 'more', 'items'})
            self.assertEqual(payload['instance_id'], self.instance)
            self.assertIs(payload['more'], expected_more)
            row, = payload['items']
            self.assertEqual(set(row), {'person_id','camera_id','event_id','at'})
            self.assertEqual(row['person_id'], self.person)
            found.append(row['event_id'])
            after = {'at':row['at'],'event_id':row['event_id']}
        self.assertEqual(found, ['A','ab/א','é','later'])
        self.assertIn('.000001', after['at'])

    def test_current_frigate_registration_and_enabled_state(self):
        self.record('removed', self.a)
        self.record('present', self.b)
        self.peer._frigate_camera_names.return_value = {'b': {}}
        self.assertEqual([item['event_id'] for item in self.fetch().json()['items']], ['present'])
        self.peer.processor.camera_enabled.return_value = False
        self.assertEqual(self.fetch().json()['items'], [])
        self.peer._frigate_camera_names.side_effect = ConnectionError()
        self.assertEqual(self.fetch().status_code, 503)

    def test_retention_corrections_legacy_and_ids(self):
        for eid, opts in [('known',{}), ('legacy',{'stable':False}), ('quiet',{'occurrence':'presence_update'}),
                          ('guessed',{'status':'uncertain'}),('other-person',{'person':str(uuid4())}),
                          ('other-site',{'instance':str(uuid4())}),('reviewed',{})]:
            self.record(eid, self.a, **opts)
        self.record('other-camera',str(uuid4()))
        with self.audit._connection() as con:
            con.execute("UPDATE events SET ground_truth='Bob' WHERE event_id='reviewed'")
        self.assertEqual([v['event_id'] for v in self.fetch().json()['items']], ['known'])
        with self.audit._connection() as con:
            con.execute("UPDATE events SET updated_ts=1 WHERE event_id='known'")
        self.audit.prune(1)
        self.assertEqual(self.fetch().json()['items'], [])
        self.peer.transport.call.assert_not_called()
        self.assertEqual(self.peer.journal.recent(), [])

    def test_access_and_validation(self):
        self.assertEqual(self.fetch(headers={}).status_code,401)
        for bad in [dict(person_id='Alice'), dict(camera_ids=[]), dict(limit=52), dict(camera_ids=[self.a,self.a]),
                    dict(start_utc='2026-12-01T00:00:00'), dict(end_utc=self.now.isoformat()),
                    dict(since_by_camera={str(uuid4()):self.now.isoformat()}),
                    dict(binding_start_by_camera={str(uuid4()):self.now.isoformat()})]:
            self.assertEqual(self.fetch(**bad).status_code,422)
        self.assertEqual(self.fetch().headers['cache-control'], 'no-store')
        self.peer.options['paired'] = False
        self.assertEqual(self.fetch().status_code,403)
        self.peer.options['paired'] = True
        self.peer.options['directory_token'] = 'y'*40
        self.assertEqual(self.fetch().status_code,403)
        self.peer.options['directory_token'] = 'x'*40
        self.peer.transport = None
        self.assertEqual(self.fetch().status_code,403)

    def test_repair_during_query_returns_no_data_and_does_not_lock_door_work(self):
        import app.access1_sightings as sightings
        search = sightings.search
        def disconnect(*args):
            def other_thread():
                with self.peer._lock:
                    self.peer.transport = None
            thread = threading.Thread(target=other_thread)
            thread.start()
            thread.join(timeout=1)
            self.assertFalse(thread.is_alive())
            return search(*args)
        with patch.object(sightings, 'search', side_effect=disconnect):
            self.assertEqual(self.fetch().status_code, 403)


class RecognitionPath(unittest.TestCase):
    def run_frigate(self):
        from test_continuous_recognition import ContinuousRecognitionTests
        f = ContinuousRecognitionTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        root = Path(f.tmp.name)
        gallery = f.gallery
        gallery.assignment_lock = threading.RLock()
        gallery.persons_dir = root/'people'
        (gallery.persons_dir/'alice').mkdir(parents=True)
        gallery.persons.return_value={'alice':{'name':'Alice'}}
        peer = Access1Integration(root, f.audit, gallery=gallery, processor=f.p,
                                  options={'enabled':True, 'paired':True, 'directory_token':'x'*40})
        f.p.access1 = peer
        f.frigate.base = 'https://frigate.internal'
        f.frigate.request.return_value = Mock(status_code=200)
        f.frigate.request.return_value.json.return_value={'cameras': {'door':{}}}
        f.set_mode('continuous')
        peer.transport = Mock()
        directory = peer.directory()
        person, = directory['people']
        camera, = directory['cameras']
        now = datetime.now(timezone.utc)
        with patch('app.continuous_recognition.camera_frame_bytes',
                   side_effect=lambda *a, **k: f.frigate.latest_frame_bytes()):
            f.frame([f.face(n=1)], now.timestamp())
            f.frame([f.face(n=2)], now.timestamp()+.5)
        self.assertEqual([m['person'] for m in f.messages()], ['Alice'])
        peer.transport.call.assert_not_called()
        self.assertEqual(peer.journal.recent(), [])
        client = TestClient(peer.directory_app())
        request = dict(person_id=person['id'], camera_ids=[camera['id']],
                       start_utc=now.replace(microsecond=0).isoformat(),
                       end_utc=(now+timedelta(minutes=5)).isoformat())
        def query(req):
            res=client.post('/access1/v1/sightings',json=req,headers={'Authorization':'Bearer '+'x'*40})
            self.assertEqual(res.status_code,200,res.text)
            return res.json()['items']
        row,=query(request)
        self.assertEqual(row['event_id'],f.messages()[0]['event_id'])
        self.assertEqual(row['camera_id'],camera['id'])
        self.assertLess(abs(datetime.fromisoformat(row['at']).timestamp()-now.timestamp()-.5),.00001)
        identity=gallery.persons_dir/'alice'/'access1-identity.json'
        identity.rename(identity.with_suffix('.old'))
        replacement=peer.person_id('alice')
        self.assertNotEqual(replacement,person['id'])
        self.assertEqual(query({**request,'person_id':replacement}),[])

    @patch.dict(os.environ, {'FACEID_EDITION':'standalone','FACEID_RECORDER':'frigate'})
    def test_frigate_recognition(self):
        self.run_frigate()

    @patch.dict(os.environ, {'FACEID_EDITION':'standalone','FACEID_RECORDER':'external'})
    def test_native_reader_frame_to_read_only_path(self):
        from test_stream_observation import StreamTests
        from app.camera_profiles import CameraProfiles
        from app import event_sources
        import time
        f = StreamTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.p.audit = AuditStore(f.root/'recognitions.db')
        f.p.camera_profiles = f.profiles = CameraProfiles(f.root/'native.json')
        f.profiles.add_direct_camera('front','rtsp://192.168.1.2/front')
        f.m.native.reader = Mock(return_value=f.reader)
        f.m.online = False
        peer = Access1Integration(f.root, f.p.audit, gallery=f.gallery, processor=f.p,
                                  options={'enabled':True,'paired':True,'directory_token':'x'*40})
        f.p.access1 = peer
        peer.transport = Mock()
        f.frigate.base = ''
        directory = peer.directory()
        person, = directory['people']
        camera, = directory['cameras']
        now = datetime.now(timezone.utc)
        eid = 'native-live-no-frigate'
        s = event_sources.sighting(source='native',event_id=eid,camera='front',kind='new',
            start_time=now.timestamp(),ended=False,
            box={'box':[0.,0.,100.,100.], 'frame_time':now.timestamp(),'space':'stream'})
        # A sequence of actual accepted native frames is spaced in camera time.
        # Build-machine load must not turn the test into a stale-frame scenario.
        monotonic_start = time.monotonic()
        elapsed = 0.0
        with patch('time.monotonic', side_effect=lambda: monotonic_start + elapsed), \
                patch('time.time', side_effect=lambda: now.timestamp() + elapsed):
            f.m.sighting(s)
            for n in (1, 2, 3):
                elapsed = n * 0.25
                f.m.sighting({**s, 'kind': 'update', 'box': {**s['box'], 'frame_time': time.time()}})
                f.frame(n)
        peer.transport.call.assert_not_called()
        session = f.m.sessions[eid]
        self.assertTrue(session['st']['done'], list(session['timeline']))
        client = TestClient(peer.directory_app())
        req = dict(person_id=person['id'],camera_ids=[camera['id']],
                   binding_start_by_camera={camera['id']:now.isoformat()},
                   start_utc=(now-timedelta(seconds=1)).isoformat(),
                   end_utc=(now+timedelta(minutes=5)).isoformat())
        def read(request):
            res=client.post('/access1/v1/sightings',json=request,headers={'Authorization':'Bearer '+'x'*40})
            self.assertEqual(res.status_code,200,res.text)
            return res.json()['items']
        row, = read(req)
        self.assertEqual((row['event_id'],row['person_id'],row['camera_id']), (eid,person['id'],camera['id']))
        # Replacing the camera under its previous label cannot transfer history.
        f.profiles.remove_direct_camera('front')
        self.assertEqual(read(req), [])  # Access1 has not refreshed its cached camera UUID.
        f.profiles.add_direct_camera('front','rtsp://192.168.1.3/new')
        self.assertEqual(read(req), [])  # Same-name replacement, old raw link start.
        new_id=peer.directory()['cameras'][0]['id']
        # S5 may retain the directory UUID if refresh misses the removal. A later
        # search day or person link cannot substitute for an actual camera re-link.
        self.assertEqual(new_id,camera['id'])
        _, floor=f.profiles.sighting_origin('front')
        new_start=now+timedelta(days=1)
        f.p.audit.start_event('replacement','front',new_start.timestamp())
        f.p.audit.finalize('replacement','recognized',person='Alice',
            sighting=(peer.config['instance_id'],person['id'],new_id,micros(new_start),floor))
        next_day={**req,'start_utc':new_start.isoformat(),'end_utc':(new_start+timedelta(days=1)).isoformat(),
                  'since_by_camera':{new_id:new_start.isoformat()}}
        self.assertEqual(read(next_day),[])
        refreshed={new_id:(new_start-timedelta(seconds=1)).isoformat()}
        self.assertEqual([v['event_id'] for v in read({**next_day,'binding_start_by_camera':refreshed})], ['replacement'])
