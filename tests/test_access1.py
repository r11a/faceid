import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from app.access1 import Access1Integration
from app.access1_transport import DoorListError, Transport
from door_pool import PAIRED, doors, switch_on, use_doors


class Audit:
    def __init__(self,path):self.path=path
    @contextmanager
    def _connection(self):
        con=sqlite3.connect(self.path)
        try:
            with con:yield con
        finally:con.close()


class Gallery:
    def __init__(self,path):
        self.persons_dir=path/'persons';self.persons_dir.mkdir();(self.persons_dir/'alice').mkdir()
        self.assignment_lock=threading.RLock();self.name='Alice'
    def persons(self):return {'alice':{'name':self.name}}


class Access1Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.gallery=Gallery(self.root);self.audit=Audit(self.root/'audit.db');self.processor=Mock(setup_walk_test=None)
        self.processor.frigate.base='https://frigate.internal:8971'
        self.processor.frigate.secure_mode=True
        self.processor.frigate.verify_tls=True
        self.processor.frigate.session.verify=True
        self.processor.frigate.username='frigate-user'
        self.processor.frigate.password='frigate-password'
        self.processor.frigate._authenticated=True
        self.response=Mock(status_code=200);self.response.json.return_value={'cameras':{'front':{}}}
        self.processor.frigate.request.return_value=self.response;self.processor.camera_enabled.return_value=True
        # Other suites reuse setUp on their own TestCase classes.
        self.integration=Access1Tests._open_integration(self,self.root,self.audit)
    def _open_integration(self, root, audit):
        service=Access1Integration(root,audit,gallery=self.gallery,processor=self.processor)
        def close_journal():
            # Windows cannot remove a live SQLite file. Drain async releases first.
            journal=service.journal
            deadline=time.monotonic()+5
            while True:
                with journal._release_cond:
                    if not journal._releases or journal._release_thread is None:
                        break
                if time.monotonic()>=deadline:
                    self.fail("Journal release did not finish")
                time.sleep(.01)
            with journal._lock:
                journal._con.close()
        self.addCleanup(close_journal)
        return service

    def event(self,**changes):
        return dict(event_id='frigate-event',slug='alice',camera='front',score=.8,evidence_ts=time.time(),
            evidence_source='secure_live_snapshot',liveness_confirmed=True,liveness_score=.9,liveness_frames=3,
            _snapshot_guard=lambda: True,
            person_id=self.integration.person_id('alice'),camera_id=self.integration.config['cameras'].get('front'),**changes)
    def ready(self):
        self.integration.directory();self.integration.transport=Mock()
        self.integration.transport.call.return_value={'status':'accepted'}
        use_doors(self.integration,self.integration.config['cameras']['front'])

    def _receipt_setup(self):
        from app.access1_receipts import Receipts
        self.ready()
        c = self.integration
        c.options = PAIRED.copy()
        c.ha_receipts = Receipts('front', ('alice',))
        c.ha_receipts.ready(c)
        self.assertIsNotNone(c.ha_receipts.pins)
        self.processor.stream_observations.evidence.return_value = (9, 'ok')
        e = self.event(native=True, stream_proof={'session': 'local'}, assignment=c.assignment('front'))
        e['evidence_source'] = 'bounded_local_stream'
        def reply(method, rid, payload=None):
            return dict(event_id=rid, status='relay_activated', reason='output_on', execution_confirmed=True)
        c.transport.call.side_effect = reply
        return c, e

    @patch('app.access1_receipts._post')
    def test_ha_receipt_after_poll_and_no_duplicate(self, post):
        c,e = self._receipt_setup()
        self.assertEqual(post.call_args.args[0], 'faceid_access1_receipts_ready')
        post.reset_mock()
        good = c.transport.call.side_effect
        c.transport.call.side_effect = lambda method,rid,payload=None: ({'status':'pending'}
            if method=='POST' else good(method,rid))
        self.assertEqual(c.present(e,defer=True)['state'],'pending')
        post.assert_not_called()
        with patch('app.access1.time.sleep'):
            c._result_once()
        self.assertEqual(post.call_count,1)
        kind,body = post.call_args.args
        self.assertEqual(kind,'faceid_access1_relay_confirmed')
        self.assertEqual(body['member'],1)
        self.assertNotIn('alice',json.dumps(body))
        self.assertEqual(body['event_id'],c.journal.recent()[0]['request_id'])
        self.assertFalse(c.journal.reserve_receipt(body['event_id'],'front','alice'))
        self.assertEqual(c.present(e)['state'],'duplicate')
        c.journal.release_later('front','alice')
        c.transport.call.side_effect = good
        self.assertEqual(c.present(dict(e,event_id='split'))['state'],'relay_activated')
        self.assertEqual(post.call_count,1)

    @patch('app.access1_receipts._post')
    def test_ha_receipt_requires_bound_fresh_live_execution(self, post):
        c,e = self._receipt_setup()
        post.reset_mock()
        result=dict(status='relay_activated',reason='output_on',execution_confirmed=True)
        now=time.time()
        job=dict(event=e,request_id='test',result=result,transport=c.transport,deadline=now+5,
                 monotonic_deadline=time.monotonic()+5,last_response=time.perf_counter())
        from app.access1_sightings import door_event_id
        rid=door_event_id(c.config['instance_id'],e['event_id'],e['person_id'],e['camera_id'])
        job['request_id']=result['event_id']=rid
        emit=lambda **changes:c.ha_receipts.publish(c,dict(job,**changes))
        with patch.object(c.journal,'reserve_receipt',return_value=True) as reserve:
            for change in [dict(status=s) for s in ('pending','dispatched','accepted','completed','denied','unconfirmed')]+[
                    dict(execution_confirmed=False),dict(execution_confirmed=1),dict(reason='other'),dict(event_id='different')]:
                emit(result=dict(result,**change))
            for change in [dict(camera='other'),dict(slug='bob'),dict(liveness_confirmed=False),
                           dict(assignment=None),dict(native=False),dict(evidence_ts=now+60),
                           dict(evidence_ts=now-15),dict(person_id='other'),dict(liveness_frames=2),
                           dict(stream_proof=None),dict(evidence_source='secure_live_snapshot')]:
                emit(event=dict(e,**change))
            emit(deadline=now-1)
            emit(monotonic_deadline=time.monotonic()-1)
            emit(last_response=time.perf_counter()-2)
            emit(transport=Mock())
            c.requests_enabled=False
            emit()
            c.requests_enabled=True
            reserve.assert_not_called()
            post.assert_not_called()
            emit()
            post.assert_called_once()
            post.reset_mock()
            c._bindings[e['camera_id']]='another-door'
            emit(event=dict(e,assignment=c.assignment('front')))
            post.assert_not_called()

    @patch('app.access1_receipts._post')
    def test_ha_receipt_timeout_is_not_retried(self, post):
        c,e=self._receipt_setup()
        post.reset_mock()
        post.side_effect=TimeoutError()
        result=c.present(e)
        self.assertEqual(result['state'],'relay_activated')
        self.assertFalse(c.journal.reserve_receipt(result['request_id'],'front','alice'))
        self.assertEqual(post.call_count,1)

    @patch('app.access1_receipts._post')
    def test_each_grant_requires_new_authorization_but_no_cooldown(self, post):
        from app.access1_receipts import configured
        c,e=self._receipt_setup()
        with patch.dict('os.environ',{'FACEID_ADDON':'1','SUPERVISOR_TOKEN':'test-only',
                        'FACEID_HA_RECEIPTS':'front:alice','FACEID_HA_EACH_GRANT':'true'},clear=True):
            c.ha_receipts=configured()
            c.ha_receipts.ready(c)
        post.reset_mock()
        e['path_visit']='continuous-history'
        self.assertEqual(c.present(e)['state'],'relay_activated')
        self.assertEqual(c.present(e)['state'],'duplicate')
        self.assertEqual(post.call_count,1)
        # Current physical state can prevent an HA action. A new door claim with
        # fresh live evidence must not be lost to the previous notification.
        c.journal.release_later('front','alice')
        self.assertEqual(c.present(dict(e,event_id='reentry'))['state'],'relay_activated')
        self.assertEqual(post.call_count,2)
        self.assertNotEqual(*[args.args[1]['event_id'] for args in post.call_args_list])

    @patch('app.access1.ENTRY8_DOOR', True)
    @patch('app.access1_receipts._post')
    def test_entry8_one_post_per_visit_without_cooldown(self, post):
        c,e=self._receipt_setup()
        c.ha_receipts.each_grant=True
        post.reset_mock()
        e['path_visit']='visit-1'
        for update in (dict(path_visit=None),dict(native=False),dict(stream_proof={}),
                       dict(liveness_frames=2),dict(liveness_frames=True),dict(event_ended=True),
                       dict(camera='other'),dict(slug='other'),dict(evidence_source='secure_live_snapshot')):
            self.assertEqual(c.present(dict(e,**update))['state'],'blocked')
        c.transport.call.assert_not_called()
        self.assertEqual(c.present(e)['state'],'relay_activated')
        c.journal.release_later('front','alice')
        self.assertEqual(c.present(dict(e,event_id='split'))['state'],'blocked')
        self.assertEqual(c.present(dict(e,event_id='back',path_visit='visit-2'))['state'],'relay_activated')
        c.journal.release_later('front','alice')
        self.assertEqual(c.present(dict(e,event_id='late-split'))['state'],'blocked')
        self.assertEqual(post.call_count,2)
        self.assertEqual(c.transport.call.call_count,2)

    @patch('app.access1.ENTRY8_DOOR', True)
    @patch('app.access1_receipts._post')
    def test_entry8_pending_dispatch_and_restart(self, post):
        c,e=self._receipt_setup()
        e['path_visit']='first-visit'
        success=c.transport.call.side_effect
        post.reset_mock()
        def respond(method,rid,payload=None):
            if method=='POST':
                return {'status':'pending'}
            if c.transport.call.call_count==2:
                return {'status':'dispatched'}
            post.assert_not_called()
            return success(method,rid)
        c.transport.call.side_effect=respond
        self.assertEqual(c.present(e)['state'],'relay_activated')
        self.assertEqual(post.call_count,1)
        self.assertEqual([call.args[0] for call in c.transport.call.call_args_list],['POST','GET','GET'])
        restarted=self._open_integration(self.root,self.audit)
        restarted.journal.release_later('front','alice')
        self.assertEqual(restarted.journal.reserve('new-id','event-2',{},camera='front',slug='alice',
                         seconds=1,visit='first-visit'),'held')

    @patch('app.mqtt_listener.ENTRY8_DOOR', True)
    @patch('app.access1.ENTRY8_DOOR', True)
    @patch('app.access1_receipts._post')
    def test_entry8_empty_door_rearms_without_splitting_history(self, post):
        from types import SimpleNamespace
        from app.native_source import NativeSource
        from app.mqtt_listener import EventProcessor, STREAM_SOURCE
        c,e=self._receipt_setup()
        c.ha_receipts.each_grant=True
        post.reset_mock()
        native=NativeSource(None,self.processor)
        native.on_release=c.journal.release_later
        p=SimpleNamespace(access1=c,stream_observations=SimpleNamespace(native=native),audit=None)
        decision=SimpleNamespace(slug='alice',person='Alice',score=.9)

        def submit(eid):
            st=dict(camera='front',native_event=True,stream_proof=e['stream_proof'],
                    access1_evidence_ts=time.time(),stream_liveness=dict(confirmed=True,live_frames=3,score=.9))
            gate=EventProcessor._submit_access1(p,eid,st,decision,STREAM_SOURCE,lambda:True)
            self.assertEqual(st['path_visit'],'first')
            if gate is None:
                self.assertTrue(c._queue.empty())
                return None
            return c._queue.get_nowait()

        first=submit('first')
        self.assertEqual(c.present(first)['state'],'relay_activated')
        self.assertIsNone(submit('still-here'))
        native.present('front',[],2)
        native.release('front')
        second=submit('return')
        self.assertEqual(second['path_visit'],'return')
        self.assertEqual(c.present(second)['state'],'relay_activated')
        self.assertIsNone(submit('split'))
        self.assertEqual(c.present(first)['state'],'blocked')
        self.assertEqual(post.call_count,2)
        self.assertEqual(c.transport.call.call_count,2)

    @patch('app.access1.ENTRY8_DOOR', True)
    @patch('app.access1_receipts._post')
    def test_entry8_get_delay_and_controller_timeout(self, post):
        c,e=self._receipt_setup()
        e['path_visit']='visit-1'
        post.reset_mock()
        job=dict(event=e,sent=10,last_response=11.33,polls=7)
        self.assertAlmostEqual(c._result_delay(job,11.33),.08)
        c.ha_receipts.each_grant=True
        self.assertAlmostEqual(c._result_delay(job,11.33),.02)
        self.assertAlmostEqual(c._result_delay(dict(job,polls=5),11.12),.03)
        self.assertAlmostEqual(c._result_delay(job,11.39),.06)
        self.assertAlmostEqual(c._result_delay(dict(job,last_response=11.7),11.7),.09)
        self.assertAlmostEqual(c._result_delay(dict(job,polls=18),11.33),.3)
        self.assertAlmostEqual(c._result_delay(dict(job,event=dict(e,camera='other')),11.33),.3)
        c.transport.call.side_effect=[{'status':'pending'},TimeoutError()]
        self.assertEqual(c.present(e)['state'],'unconfirmed')
        c.journal.release_later('front','alice')
        self.assertEqual(c.present(dict(e,event_id='late'))['state'],'blocked')
        post.assert_not_called()
        self.assertEqual([call.args[0] for call in c.transport.call.call_args_list],['POST','GET'])

    def test_each_grant_replay_protection_survives_other_people_and_restart(self):
        from app.access1_journal import RequestJournal
        j=self.integration.journal
        for rid,slug in [('a','alice'),('b','bob'),('a2','alice')]:
            self.assertEqual(j.reserve(rid,rid,{},camera='front',slug=slug,seconds=1,claim=False),'reserved')
            self.assertFalse(j.reserve_receipt(rid,'front',slug,each_grant=True))
            self.assertTrue(j.update(rid,'relay_activated',{}))
            self.assertTrue(j.reserve_receipt(rid,'front',slug,each_grant=True))
        other=RequestJournal(j.path)
        try:
            self.assertFalse(other.reserve_receipt('a','front','alice',each_grant=True))
            self.assertFalse(other.reserve_receipt('b','front','bob',each_grant=True))
            self.assertFalse(other.reserve_receipt('a2','front','alice',each_grant=True))
        finally:
            other._con.close()

    def test_receipt_camera_window_survives_restart(self):
        from app.access1_journal import RequestJournal
        j=self.integration.journal
        start=time.time()
        def reserve(journal, idx, slug, delta):
            with patch('app.access1_journal.time.time',return_value=start+delta):
                self.assertEqual(journal.reserve(idx,idx,{},camera='front',slug=slug,seconds=1,claim=False),'reserved')
                self.assertTrue(journal.update(idx,'relay_activated',{}))
                return journal.reserve_receipt(idx,'front',slug)
        self.assertTrue(reserve(j,'one','alice',0))
        other=RequestJournal(j.path)
        try:
            self.assertFalse(reserve(other,'two','bob',6))
            self.assertTrue(reserve(other,'three','bob',9))
            self.assertFalse(reserve(other,'four','alice',20))
            self.assertTrue(reserve(other,'five','alice',31))
        finally:
            other._con.close()

    @patch('app.access1_receipts._post')
    def test_one_ha_event_per_continuous_visit_after_cooldown(self, post):
        c,e = self._receipt_setup()
        post.reset_mock()
        e['path_visit']='same-visit'
        self.assertEqual(c.present(e)['state'],'relay_activated')
        self.assertEqual(post.call_count,1)
        for i,visit in enumerate(('same-visit','new-visit'),1):
            c.journal.release_later('front','alice')
            now=time.time()+i*40
            with patch('app.access1.time.time',return_value=now):
                result=c.present(dict(e,event_id='split-'+str(i),path_visit=visit,evidence_ts=now))
            self.assertEqual(result['state'],'relay_activated')
            self.assertEqual(post.call_count,i)
        self.assertFalse(any('path_visit' in args.args[2] for args in c.transport.call.call_args_list))

    @patch('app.access1_receipts._post')
    def test_pending_authorized_and_dispatch_never_trigger_a_receipt(self, post):
        c,e=self._receipt_setup()
        post.reset_mock()
        replies=iter(['pending','dispatched','unconfirmed','blocked'])
        def reply(method,rid,payload=None):
            return dict(event_id=rid,status=next(replies),reason='authorized',execution_confirmed=False)
        c.transport.call.side_effect=reply
        with patch('app.access1.time.sleep'):
            self.assertEqual(c.present(e)['state'],'blocked')
        post.assert_not_called()
        self.assertEqual([m.args[0] for m in c.transport.call.call_args_list],['POST','GET','GET','GET'])

    @patch('app.access1_receipts._post')
    def test_result_cadence_scoped_and_bounded(self, post):
        c,e=self._receipt_setup()
        job=dict(event=e,sent=10,last_response=11,polls=4)
        self.assertAlmostEqual(c._result_delay(job,11),.08)
        self.assertEqual(c._result_delay(job,11.1),0)
        self.assertAlmostEqual(c._result_delay(dict(job,polls=18),11),.3)
        self.assertAlmostEqual(c._result_delay(dict(job,last_response=12),12),.08)
        self.assertAlmostEqual(c._result_delay(dict(job,last_response=13),13),.08)
        self.assertAlmostEqual(c._result_delay(dict(job,last_response=14),14),.3)
        for change in [dict(camera='other'),dict(slug='other'),dict(native=False),dict(liveness_confirmed=False)]:
            self.assertAlmostEqual(c._result_delay(dict(job,event=dict(e,**change)),11),.3)
        self.assertAlmostEqual(c._result_delay(dict(job,failure_reason='timeout'),11),.3)

    @patch('app.access1_receipts._post')
    def test_repair_during_get_delay_aborts_old_request(self, post):
        c,e=self._receipt_setup()
        post.reset_mock()
        previous=c.transport
        previous.call.side_effect=lambda *a:{'status':'pending'}
        with patch('app.access1.time.sleep',side_effect=lambda _:setattr(c,'transport',Mock())):
            result=c.present(e)
        self.assertEqual(result['state'],'unconfirmed')
        self.assertEqual(previous.call.call_count,1)
        c.transport.call.assert_not_called()
        post.assert_not_called()

    @patch('app.access1_receipts._post')
    def test_changed_door_permission_during_reservation_blocks_notification(self, post):
        c,e=self._receipt_setup()
        post.reset_mock()
        def revoke(*args,**kwargs):
            c.requests_enabled=False
            return True
        with patch.object(c.journal,'reserve_receipt',side_effect=revoke):
            self.assertEqual(c.present(e)['state'],'relay_activated')
        post.assert_not_called()

    def test_ha_receipts_are_opt_in_and_use_fixed_supervisor_route(self):
        from app.access1_receipts import configured, _post, READY
        with patch.dict('os.environ',{'FACEID_ADDON':'1','SUPERVISOR_TOKEN':'test-only'},clear=True) as env:
            self.assertIsNone(configured())
            for value in ('front:', 'front:*', 'front:alice,alice', 'front:alice,', 'front:alice, bob'):
                env['FACEID_HA_RECEIPTS']=value
                self.assertIsNone(configured())
            env['FACEID_HA_RECEIPTS']='front:alice,bob'
            self.assertEqual(configured().slugs,('alice','bob'))
            with patch('app.access1_receipts.http.client.HTTPConnection') as http:
                http.return_value.getresponse.return_value.status=200
                _post(READY,{})
                http.assert_called_once_with('supervisor',timeout=0.8)
                self.assertEqual(http.return_value.request.call_args.args[:2],('POST','/core/api/events/'+READY))
                http.return_value.close.assert_called_once()

    def test_direct_membership_does_not_load_directory_or_accept_removed_person(self):
        self.gallery.has_person=Mock(return_value=True)
        self.gallery.persons=Mock(side_effect=AssertionError("directory read"))
        with patch.object(Gallery,'has_person',self.gallery.has_person,create=True):
            self.assertTrue(self.integration.person_id('alice'))
            self.gallery.has_person.return_value=False
            with self.assertRaises(ValueError):
                self.integration.person_id('alice')

    def test_walk_test_started_after_enqueue_blocks_pending_post(self):
        from app.setup_wizard import WalkTest
        self.ready()
        walk = self.processor.setup_walk_test = WalkTest()
        self.integration.enqueue(self.event())
        queued = self.integration._queue.get_nowait()
        walk.start('front')
        result = self.integration.present(queued)
        self.assertEqual((result['state'], result['reason']), ('blocked', 'walk_test_active'))
        self.integration.transport.call.assert_not_called()
        self.assertTrue(queued['_post_gate'].is_set())
        self.assertEqual(self.integration.journal.recent()[0]['state'], 'blocked')

    def test_walk_test_cannot_start_while_post_is_already_in_flight(self):
        from app.setup_wizard import WalkTest, WalkTestConflict
        self.ready()
        walk = self.processor.setup_walk_test = WalkTest()
        def post(*args):
            with self.assertRaises(WalkTestConflict):
                walk.start('front')
            return {'status':'accepted'}
        self.integration.transport.call.side_effect = post
        self.assertEqual(self.integration.present(self.event())['state'], 'accepted')
        self.assertTrue(walk.start('front')['active'])

    def test_recent_recordings_never_submit_even_with_legacy_live_label_or_secure_off(self):
        self.ready()
        for secure in (True, False):
            if not secure:
                self.integration.set_security(False, True, 'admin')
            for source in ('recording', 'secure_live_hires'):
                with self.subTest(secure=secure, source=source):
                    event = self.event()
                    event['evidence_source'] = source
                    self.assertEqual(self.integration.present(event), {
                        'state': 'blocked', 'reason': 'evidence_not_live',
                    })
        self.integration.transport.call.assert_not_called()

    def test_secure_defaults_on_and_off_requires_approval(self):
        self.ready();self.processor.frigate.verify_tls=False;self.processor.frigate.session.verify=False
        self.assertTrue(self.integration.secure)
        self.assertEqual(self.integration.present(self.event())['reason'],'camera_transport_untrusted')
        with self.assertRaises(ValueError):self.integration.set_security(False,False,'admin')
        self.assertTrue(self.integration.secure)
        self.integration.set_security(False,True,'admin')
        self.assertFalse(self.integration.camera_evidence_ready())
        self.assertTrue(self.integration.camera_evidence_ready(strict=False))
        self.assertEqual(self.integration.present(self.event())['state'],'accepted')
        self.assertFalse(self.processor.frigate.verify_tls)
        self.assertFalse(self.processor.frigate.session.verify)
        self.assertEqual(self.integration.status()['last_submission']['state'],'accepted')

    def test_secure_off_preserves_remaining_gates(self):
        self.ready();self.integration.set_security(False,True,'admin')
        self.processor.frigate.verify_tls=False;self.processor.frigate.session.verify=False
        for changes in ({'evidence_ts':time.time()-11},{'event_ended':True},
                        {'liveness_confirmed':False},{'evidence_source':'snapshot'},
                        {'camera_id':'wrong'},{'person_id':'wrong'}):
            event=self.event();event.update(changes)
            self.assertEqual(self.integration.present(event)['state'],'blocked')
        self.processor.frigate._authenticated=False
        self.assertEqual(self.integration.present(self.event())['state'],'blocked')
        self.processor.frigate._authenticated=True
        self.processor.frigate.base='http://frigate:8971'
        self.assertEqual(self.integration.present(self.event())['state'],'blocked')
        self.integration.transport.call.assert_not_called()

    def test_security_persistence_reenable_and_corrupt_defaults(self):
        self.integration.set_security(False,True,'admin')
        restarted=self._open_integration(self.root,self.audit)
        self.assertFalse(restarted.secure)
        restarted.set_security(True,False,'admin')
        self.assertTrue(self._open_integration(self.root,self.audit).secure)
        for content in ('{broken','[]','{"secure":false}','{"secure":false,"risk_acknowledged":true}'):
            self.integration.security_path.write_text(content)
            self.assertTrue(self._open_integration(self.root,self.audit).secure)

    def test_security_api_admin_guard_ack_and_strict_boolean(self):
        from fastapi import FastAPI, HTTPException
        from fastapi.testclient import TestClient
        from app.access1 import register_access1_routes
        from app.access1_admin import require_pairing_admin
        self.processor.access1=self.integration
        app=FastAPI();register_access1_routes(app,self.processor,self.gallery,self.root)
        client=TestClient(app)
        self.assertEqual(client.post('/api/access1/security',json={'secure':False,'risk_acknowledged':True}).status_code,403)
        app.dependency_overrides[require_pairing_admin]=lambda:'verified-admin'
        self.assertEqual(client.post('/api/access1/security',json={'secure':False}).status_code,400)
        self.assertEqual(client.post('/api/access1/security',json={'secure':'false','risk_acknowledged':True}).status_code,422)
        response=client.post('/api/access1/security',json={'secure':False,'risk_acknowledged':True})
        self.assertEqual(response.status_code,200);self.assertEqual(response.json(),{'secure':False})
        self.assertEqual(response.headers['cache-control'],'no-store')
        self.assertEqual(client.post('/api/access1/security',json={'secure':True}).json(),{'secure':True})

    def test_assignments_survive_a_lost_connection_but_not_an_invalid_answer(self):
        self.integration.directory()
        self.assertEqual((self.integration.door_names,self.integration.status()['door_cameras']),(frozenset(),None))
        self.integration.options=dict(PAIRED)
        transport=self.integration.transport=Mock()
        switch_on(self.integration,'front')
        front=self.integration.config['cameras']['front']
        transport.report_security.return_value=doors(front)
        self.assertTrue(self.integration._report_security_once())
        self.assertEqual(self.integration.door_names,frozenset({'front'}))
        self.assertNotIn(PAIRED['access1_token'],self.integration.path.read_text())
        for error,wait in ((OSError('offline'),None),(DoorListError('no list'),'access1_answer_invalid')):
            transport.report_security.side_effect=error
            self.assertFalse(self.integration._report_security_once())
            # Both keep the last doors on display; only a lost connection leaves requests on.
            self.assertEqual((self.integration.door_names,self.integration.not_ready()),(frozenset({'front'}),wait))
        transport.report_security.side_effect=None
        self.assertTrue(self.integration._report_security_once())
        self.assertIsNone(self.integration.not_ready())
        transport.report_security.return_value=doors()
        self.assertTrue(self.integration._report_security_once())
        self.assertEqual((self.integration.door_names,self.integration.status()['door_cameras']),(frozenset(),[]))

    def test_a_list_from_the_previous_pairing_is_ignored(self):
        self.ready()
        front=self.integration.config['cameras']['front']
        def paired_anew(*args):
            self.integration.transport=Mock();self.integration.forget_door_cameras()
            return doors(front)
        self.integration.transport.report_security.side_effect=paired_anew
        self.assertFalse(self.integration._report_security_once())
        self.assertEqual((self.integration.door_names,self.integration.status()['door_cameras']),(frozenset(),None))

    def test_queued_work_is_not_sent_once_the_camera_lost_its_door(self):
        self.ready()
        self.integration.enqueue(self.event())
        use_doors(self.integration)
        self.assertEqual(self.integration.present(self.integration._queue.get_nowait())['reason'],'camera_not_on_a_door')
        self.integration.transport.call.assert_not_called()

    def test_status_report_has_no_access_side_effects(self):
        self.ready();self.integration.secure=False
        self.integration.transport.report_security.return_value=doors()
        self.integration._report_security_once()
        first=self.integration.transport.report_security.call_args_list[0]
        self.assertEqual(first.args,(self.integration.config['instance_id'],False,None))
        self.integration.transport.call.assert_not_called()
        self.assertEqual(self.integration.recent(),[])
        self.integration.transport.report_security.side_effect=OSError('offline')
        self.assertFalse(self.integration._report_security_once())
        self.integration.set_security(True,False,'admin')
        self.assertTrue(self.integration._security_changed.is_set())

    def test_auto_connection_check_caches_and_never_finishes_pairing_or_enables_access(self):
        self.assertEqual(self.integration.connection_status()['state'],'not_connected')
        self.ready();self.integration.transport.check_connection.return_value={'requests_enabled':False}
        self.assertEqual(self.integration.connection_status(),{'state':'connected','requests_enabled':False})
        self.integration.connection_status()
        self.integration.transport.check_connection.assert_called_once()
        self.integration.transport.call.assert_not_called()
        self.integration._connection_check_cache=None
        self.integration.transport.check_connection.side_effect=ValueError('PRIVATE')
        self.assertEqual(self.integration.connection_status(),{'state':'unavailable','requests_enabled':None})
        self.integration.transport=None
        self.assertEqual(self.integration.connection_status()['state'],'not_connected')

    def test_disabled_default(self):
        self.integration.start();self.assertIsNone(self.integration.server)
        self.assertEqual(self.integration.present(self.event())['state'],'blocked')
    def test_stable_person_identity_and_recreation(self):
        first=self.integration.person_id('alice');self.gallery.name='Renamed'
        self.assertEqual(first,self.integration.directory()['people'][0]['id'])
        shutil.rmtree(self.gallery.persons_dir/'alice');(self.gallery.persons_dir/'alice').mkdir()
        self.assertNotEqual(first,self.integration.person_id('alice'))
    def test_directory_has_no_credentials_images_or_users(self):
        value=self.integration.directory()
        self.assertEqual(set(value),{'schema_version','instance_id','people','cameras'})
        self.assertEqual(set(value['people'][0]),{'id','name'})
        first=value['cameras'][0]['id'];self.response.status_code=503
        with self.assertRaises(ValueError):self.integration.directory()
        self.response.status_code=200;self.assertEqual(first,self.integration.directory()['cameras'][0]['id'])
        self.response.json.return_value={'cameras':{}};self.integration.directory()
        self.response.json.return_value={'cameras':{'front':{}}}
        self.assertNotEqual(first,self.integration.directory()['cameras'][0]['id'])
    def test_unconfigured_frigate_empty_directory_has_no_access_side_effects(self):
        self.processor.frigate.base=''
        self.gallery.persons=Mock(return_value={})
        self.integration.transport=Mock()
        value=self.integration.directory()
        self.assertEqual(value,{'schema_version':'1.0','instance_id':self.integration.config['instance_id'],
                                'people':[],'cameras':[]})
        self.processor.frigate.request.assert_not_called()
        self.integration.transport.call.assert_not_called()
        self.assertEqual(self.integration.recent(),[])
        self.assertEqual(self.integration._queue.qsize(),0)

    def test_unconfigured_frigate_preserves_people_and_camera_identity(self):
        original=self.integration.directory()
        self.processor.frigate.request.reset_mock()
        self.processor.frigate.base='  '
        empty=self.integration.directory()
        self.assertEqual(empty['cameras'],[])
        self.assertEqual(empty['people'],original['people'])
        self.processor.frigate.request.assert_not_called()
        self.processor.frigate.base='https://frigate.internal:8971'
        self.assertEqual(self.integration.directory(),original)

    def test_configured_frigate_errors_are_not_an_empty_directory(self):
        for status in (401,403,503):
            with self.subTest(status=status):
                self.response.status_code=status
                with self.assertRaises(ValueError):self.integration.directory()
        self.response.status_code=200
        self.response.json.return_value={'cameras':None}
        with self.assertRaises(ValueError):self.integration.directory()
        self.processor.frigate.request.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):self.integration.directory()

    def test_faceid_only_cameras_join_the_directory_and_keep_their_id(self):
        # 6.10.1: a camera added to FaceID only (not in Frigate) gets an Access1 camera id.
        self.processor.camera_profiles.direct_cameras.return_value=['nvr2','front']
        value=self.integration.directory()
        self.assertEqual([item['name'] for item in value['cameras']],['front','nvr2'])
        first={item['name']:item['id'] for item in value['cameras']}
        self.assertEqual(first,{item['name']:item['id'] for item in self.integration.directory()['cameras']})
        self.ready();use_doors(self.integration,*first.values())
        event={**self.event(),'camera':'nvr2','camera_id':first['nvr2']}
        self.assertEqual(self.integration.present(event)['state'],'accepted')
        self.processor.camera_profiles.direct_cameras.return_value=[]
        self.assertEqual([item['name'] for item in self.integration.directory()['cameras']],['front'])
        self.processor.camera_profiles.direct_cameras.side_effect=OSError()
        self.assertEqual([item['name'] for item in self.integration.directory()['cameras']],['front'])

    def test_direct_only_directory_preserves_frigate_ids_and_retires_removed_direct_ids(self):
        front=self.integration.directory()['cameras'][0]
        self.processor.frigate.base=''
        self.processor.frigate.request.reset_mock()
        self.processor.camera_profiles.direct_cameras.return_value=['nvr']
        direct=self.integration.directory()['cameras']
        self.assertEqual([entry['name'] for entry in direct],['nvr'])
        self.assertEqual(self.integration.directory()['cameras'],direct)
        self.processor.camera_profiles.direct_cameras.side_effect=OSError()
        self.assertEqual(self.integration.directory()['cameras'],[])
        self.processor.camera_profiles.direct_cameras.side_effect=None
        self.assertEqual(self.integration.directory()['cameras'],direct)
        self.processor.camera_profiles.direct_cameras.return_value=[]
        self.assertEqual(self.integration.directory()['cameras'],[])
        self.processor.camera_profiles.direct_cameras.return_value=['nvr']
        self.assertNotEqual(self.integration.directory()['cameras'],direct)
        self.processor.frigate.request.assert_not_called()
        self.processor.frigate.base='https://frigate.internal:8971'
        self.assertIn(front,self.integration.directory()['cameras'])

    def test_camera_disable_hides_directory_entry_without_rotating_identity(self):
        original = self.integration.directory()['cameras'][0]['id']
        self.processor.camera_enabled.return_value = False
        self.assertEqual(self.integration.directory()['cameras'], [])
        self.processor.camera_enabled.return_value = True
        self.assertEqual(self.integration.directory()['cameras'][0]['id'], original)

    def test_one_event_no_duplicate_or_policy_fields(self):
        self.ready();event=self.event();self.assertEqual(self.integration.present(event)['state'],'accepted')
        self.assertEqual(self.integration.present(event)['state'],'duplicate')
        self.integration.transport.call.assert_called_once()
        payload=self.integration.transport.call.call_args.args[2]
        self.assertEqual(payload['liveness']['confirmed_frames'],3)
        self.assertFalse({'user_id','reader_id','duration','relay','allow'} & payload.keys())
    def test_pending_time_is_distinct_from_post_and_never_replays(self):
        self.ready()
        self.integration.transport.call.side_effect=[{'status':'pending'},{'status':'relay_activated'}]
        with patch.object(self.integration,'_capture') as capture:
            self.assertEqual(self.integration.present(self.event())['state'],'relay_activated')
        self.assertEqual([c.args[0] for c in self.integration.transport.call.call_args_list],['POST','GET'])
        stages=[c.args[1] for c in capture.call_args_list]
        for key in ('access1_post_http','access1_pending_wait','access1_poll_response'):
            self.assertIn(key,stages)

    def test_observed_execution_is_timed_without_inferring_physical_opening(self):
        self.ready()
        self.integration.transport.call.side_effect=[
            {'status':'pending'}, {'status':'dispatched'},
            {'status':'relay_activated','execution_confirmed':True,'door_open_confirmed':False}]
        with patch('app.access1.time.sleep'), patch.object(self.integration,'_capture') as capture:
            result=self.integration.present(self.event())
        self.assertFalse(result['door_open_confirmed'])
        self.assertEqual([c.args[0] for c in self.integration.transport.call.call_args_list],['POST','GET','GET'])
        self.assertNotIn('faceid_timing_ms',self.integration.transport.call.call_args_list[0].args[2])
        times=json.loads(self.integration.journal.recent()[0]['result'])['faceid_timing_ms']
        self.assertLessEqual(times['first_response'],times['dispatch'])
        self.assertLessEqual(times['dispatch'],times['execution'])
        self.assertEqual(times['execution'],times['last_response'])
        self.assertEqual([c.args[1] for c in capture.call_args_list].count('access1_first_execution_report'),1)

    def test_lost_response_only_queries_result(self):
        self.ready();self.integration.transport.call.side_effect=[TimeoutError(),{'status':'accepted'}]
        self.assertEqual(self.integration.present(self.event())['state'],'accepted')
        self.assertEqual([call.args[0] for call in self.integration.transport.call.call_args_list],['POST','GET'])
    def test_stale_and_untrusted_evidence_never_submitted(self):
        self.ready()
        for changes in ({'evidence_ts':time.time()-11},{'evidence_source':'snapshot'},
                        {'evidence_source':'clip:12'},
                        {'liveness_confirmed':False},{'event_ended':True}):
            event=self.event();event.update(changes);self.assertEqual(self.integration.present(event)['state'],'blocked')
        self.integration.transport.call.assert_not_called()

    def test_unknown_person_or_camera_never_submits_identity(self):
        self.ready()
        event = self.event()
        event['camera'] = 'unmapped-camera'
        self.assertEqual(self.integration.present(event)['state'], 'blocked')
        event = self.event()
        event['slug'] = 'unknown-person'
        with self.assertLogs('faceid.access1', level='WARNING'):
            self.integration.enqueue(event)
        self.assertTrue(self.integration._queue.empty())
        self.integration.transport.call.assert_not_called()

    def test_secure_label_cannot_bypass_actual_camera_transport_and_login(self):
        self.ready()
        frigate = self.processor.frigate
        for attribute, unsafe in (
            ('base', 'http://frigate.internal:5000'), ('secure_mode', False),
            ('verify_tls', False), ('_authenticated', False),
            ('username', ''), ('password', ''),
        ):
            with self.subTest(attribute=attribute):
                self.integration.transport.call.reset_mock()
                original = getattr(frigate, attribute)
                setattr(frigate, attribute, unsafe)
                try:
                    event = self.event()
                    event['event_id'] = f'unsafe-{attribute}'
                    result = self.integration.present(event)
                    self.assertEqual(result['state'], 'blocked')
                    self.integration.transport.call.assert_not_called()
                finally:
                    setattr(frigate, attribute, original)
        for index, unsafe in enumerate((False, None, '')):
            with self.subTest(session_verify=unsafe):
                frigate.session.verify = unsafe
                self.integration.transport.call.reset_mock()
                event = self.event()
                event['event_id'] = f'unsafe-session-verify-{index}'
                self.assertEqual(self.integration.present(event)['state'], 'blocked')
                self.integration.transport.call.assert_not_called()

    def test_camera_disabled_after_enqueue_never_submits_queued_identity(self):
        self.ready()
        self.integration.enqueue(self.event())
        queued = self.integration._queue.get_nowait()
        self.processor.camera_enabled.return_value = False
        self.assertEqual(self.integration.present(queued)['state'], 'blocked')
        self.integration.transport.call.assert_not_called()
    def test_restart_does_not_replay(self):
        self.ready();self.integration.present(self.event())
        restarted=self._open_integration(self.root,self.audit)
        self.assertEqual(restarted.config['instance_id'],self.integration.config['instance_id'])
        self.assertEqual(restarted._queue.qsize(),0)

    def test_recreated_person_cannot_retarget_queued_event(self):
        self.ready();self.integration.enqueue(self.event());queued=self.integration._queue.get_nowait()
        shutil.rmtree(self.gallery.persons_dir/'alice');(self.gallery.persons_dir/'alice').mkdir()
        self.assertEqual(self.integration.present(queued)['state'],'blocked')
        self.integration.transport.call.assert_not_called()
    def test_wildcard_and_public_listener_forbidden(self):
        for host in ('0.0.0.0','::','127.0.0.1','8.8.8.8','169.254.169.254'):
            self.integration.options={'bind_address':host}
            with self.assertRaises(ValueError):self.integration.start_directory()
    def test_directory_auth_is_separate(self):
        self.integration.options={'directory_token':'directory-test-'+'x'*32}
        app=self.integration.directory_app()
        async def call(token):
            messages=[]
            async def receive():return {'type':'http.request','body':b'','more_body':False}
            async def send(value):messages.append(value)
            await app(dict(type='http',asgi={'version':'3.0'},http_version='1.1',method='GET',scheme='https',
                path='/access1/v1/directory',raw_path=b'/access1/v1/directory',query_string=b'',
                headers=[(b'authorization',('Bearer '+token).encode())],server=('fixture',8601),client=('127.0.0.1',1),root_path=''),receive,send)
            return messages[0]['status']
        self.assertEqual(asyncio.run(call('acs_face_wrong_service_token')),401)
        self.assertEqual(asyncio.run(call(self.integration.options['directory_token'])),200)
        self.processor.frigate.base=''
        self.gallery.persons=Mock(return_value={})
        self.assertEqual(asyncio.run(call('wrong')),401)
        self.assertEqual(asyncio.run(call(self.integration.options['directory_token'])),200)
        self.processor.frigate.base='https://frigate.internal:8971'
        self.response.status_code=503
        self.assertEqual(asyncio.run(call(self.integration.options['directory_token'])),503)

    def test_connection_check_uses_separate_auth_and_never_presents_identity(self):
        self.integration.options={'directory_token':'directory-test-'+'x'*32}
        self.integration.transport=Mock()
        self.integration.transport.check_connection.return_value={
            'instance_id':self.integration.config['instance_id'],
            'status':'connection_verified','requests_enabled':False}
        app=self.integration.directory_app()
        async def call(token):
            messages=[]
            async def receive():return {'type':'http.request','body':b'','more_body':False}
            async def send(value):messages.append(value)
            await app(dict(type='http',asgi={'version':'3.0'},http_version='1.1',method='GET',scheme='https',
                path='/access1/v1/connection',raw_path=b'/access1/v1/connection',query_string=b'',
                headers=[(b'authorization',('Bearer '+token).encode())],server=('fixture',8601),client=('127.0.0.1',1),root_path=''),receive,send)
            return messages[0]['status']
        self.assertEqual(asyncio.run(call('wrong')),401)
        self.integration.transport.check_connection.assert_not_called()
        self.assertEqual(asyncio.run(call(self.integration.options['directory_token'])),200)
        self.integration.transport.check_connection.assert_called_once_with(self.integration.config['instance_id'])
        self.integration.transport.call.assert_not_called()
        self.assertEqual(self.integration.recent(),[])
        self.integration.transport.check_connection.side_effect=ValueError('PRIVATE')
        self.assertEqual(asyncio.run(call(self.integration.options['directory_token'])),502)
        self.integration.transport=None
        self.assertEqual(asyncio.run(call(self.integration.options['directory_token'])),409)

    def test_transport_connection_check_validates_identity_and_does_not_post(self):
        from uuid import uuid4
        instance=str(uuid4())
        with patch('app.access1_transport.ssl.create_default_context'),patch('app.access1_transport.http.client.HTTPSConnection') as connection:
            response=connection.return_value.getresponse.return_value
            response.status=200
            response.read.return_value=json.dumps({'instance_id':instance,'status':'connection_verified','requests_enabled':False}).encode()
            transport=Transport('https://backend.internal:8445','acs_face_'+'x'*40,'fixture-ca')
            self.assertFalse(transport.check_connection(instance)['requests_enabled'])
            self.assertEqual(connection.return_value.request.call_args.args,('GET','/faceid/v1/connection'))
            with self.assertRaises(ValueError):transport.check_connection(str(uuid4()))
            response.status=403
            with self.assertRaises(ValueError):transport.check_connection(instance)
    def test_old_history_is_preserved_not_executable(self):
        # 7.6.11: the oldest schema in audit.db is copied once into the request journal.
        other=Path(tempfile.mkdtemp());self.addCleanup(shutil.rmtree,other,True)
        audit=Audit(other/'audit.db')
        with audit._connection() as con:
            con.execute('CREATE TABLE access1_attempts(request_id TEXT,face_event_id TEXT,user_id TEXT,reader_id TEXT,ts REAL,state TEXT)')
            con.execute("INSERT INTO access1_attempts VALUES('old','event','user','reader',1,'pending')")
        shutil.copytree(self.root/'persons',other/'persons')
        migrated=self._open_integration(other,audit)
        self.assertEqual(migrated.recent()[0]['state'],'historical')
        self.assertEqual(json.loads(migrated.recent()[0]['result'])['user_id'],'user')

    def test_transport_tls_and_result_contract(self):
        from uuid import uuid4
        event=str(uuid4());token='acs_face_'+'x'*40
        with patch('app.access1_transport.ssl.create_default_context') as tls,patch('app.access1_transport.http.client.HTTPSConnection') as connection:
            transport=Transport('https://access1.internal:8445',token,'/ssl/ca.pem')
            tls.assert_called_once_with(cafile='/ssl/ca.pem')
            response=connection.return_value.getresponse.return_value;response.status=200
            response.read.return_value=json.dumps({'event_id':event,'source':'faceid','status':'accepted','execution_confirmed':True}).encode()
            self.assertEqual(transport.call('POST',event,{'event_id':event})['status'],'accepted')
            self.assertEqual(connection.call_args.kwargs['context'],tls.return_value)
            self.assertEqual(connection.return_value.request.call_args.kwargs['headers']['Authorization'],'Bearer '+token)
            response.status=302
            with self.assertRaises(ValueError):transport.call('POST',event,{})
            response.status=200;response.read.return_value=b'{}'
            with self.assertRaises(ValueError):transport.call('GET',event)
        with self.assertRaises(ValueError):Transport('http://access1',token,None)


if __name__=='__main__':unittest.main()
