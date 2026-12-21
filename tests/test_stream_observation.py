"""Offline admission-contract tests; no camera/network/relay is contacted."""
import json
from pathlib import Path
import tempfile
import time
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from door_pool import use_doors
from app.camera_profiles import CameraProfiles
from app.mqtt_listener import EventProcessor
from app.liveness import LivenessDetector
from app.access1 import Access1Integration
from app.live_frames import LiveFrameReader, LiveFramePool
from app.frigate_api import FrigateAPI
from test_access1 import Audit, Gallery


class ImmediateExecutor:
    def submit(self,fn,*args):
        future=Future()
        try:future.set_result(fn(*args))
        except Exception as error:future.set_exception(error)
        return future


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.profiles=CameraProfiles(self.root/'profiles.json')
        self.profiles.update('front',min_face_px=24,role='entry',observation_source='frigate_restream',trust_local_video_network=True)
        self.reader=SimpleNamespace(generation=1,record=None,frame_record=lambda:self.reader.record)
        self.frigate=SimpleNamespace(live_frames=SimpleNamespace(acquire_observation=Mock(return_value=self.reader),release_observation=Mock()),
            _live_url=lambda _: 'rtsp://frigate:8554/front',association_frame=Mock(return_value=np.zeros((100,100,3),np.uint8)))
        self.faces=[]
        self.engine=SimpleNamespace(detect_faces=lambda image:[self.face(0)] if image[0,0,0]==0 else self.faces,
                                    embed_face=lambda image,face:face)
        self.gallery=Gallery(self.root)
        self.gallery.match_candidates=Mock(return_value=[('alice','Alice',.9),('other','Other',.1)])
        self.gallery.match_ignored_detail=Mock(return_value=(0,None,None))
        self.p=EventProcessor({'faceid':{}},self.engine,self.gallery,self.frigate)
        self.p.camera_profiles=self.profiles
        self.p.liveness=LivenessDetector()
        self.p.liveness.analyze=Mock(return_value={'state':'live','live':True,'score':.9,'face_px':80})
        self.p._publish_recognition=Mock();self.p._publish_notification=Mock();self.p._flush_samples=Mock()
        self.integration=Access1Integration(self.root,Audit(self.root/'audit.db'),gallery=self.gallery,processor=self.p)
        self.integration.config['cameras']['front']='camera-1'
        self.integration.transport=Mock()
        self.integration.transport.report_security.side_effect=OSError('no exchange in this test')
        use_doors(self.integration,'camera-1')
        self.integration.transport.call.return_value={'status':'relay_activated','reason':'output_on','execution_confirmed':True}
        self.p.access1=self.integration
        self.m=self.p.stream_observations
        self.m._quality=lambda *args:SimpleNamespace(usable=True,score=.9,frontal=.8,to_dict=lambda:{'score':.9,'sharpness':100,'frontal':.8})
        quality=patch('app.subject_association.measure_face_quality',side_effect=lambda *a,**k:self.m._quality(*a))
        quality.start();self.addCleanup(quality.stop)
        self.m.anchor_executor.shutdown(wait=True)
        self.m.anchor_executor=ImmediateExecutor()
        self.addCleanup(self.m.executor.shutdown,wait=True)

    def face(self,n,bbox=None,other=False):
        vector=np.array([n/100,1.] if other else [1.,n/100],np.float32)
        return SimpleNamespace(bbox=np.array(bbox or [0,0,80,80],np.float32),normed_embedding=vector/np.linalg.norm(vector),det_score=.99)

    def trigger(self,eid='event-1',kind='new',**changes):
        after={'id':eid,'camera':'front','label':'person','start_time':time.time(),**changes}
        self.p._on_message(None,None,SimpleNamespace(topic='frigate/events',payload=json.dumps({'type':kind,'after':after}).encode(),retain=False))
        return self.m.sessions.get(eid)

    def frame(self,n,faces=None):
        self.faces=faces if faces is not None else [self.face(n)]
        self.reader.record={'sequence':n,'generation':self.reader.generation,'arrived':time.monotonic(),
                            'pts_ms':1000+n*250,'image':np.full((100,100,3),n,np.uint8)}
        self.m._step('front')

    def confirmed(self):
        s=self.trigger()
        for n in (1,2,3):self.frame(n)
        return s

    def test_integrated_mqtt_anchor_three_samples_and_access1_result(self):
        s=self.trigger()
        for n in (1,2):
            self.frame(n);self.assertTrue(self.integration._queue.empty())
        self.frame(3)
        self.assertEqual(s['st']['stream_samples'],3)
        self.assertTrue(s['st']['done'])
        event=self.integration._queue.get_nowait()
        self.assertEqual(event['evidence_source'],'bounded_local_stream')
        result=self.integration.present(event)
        self.assertEqual(result['state'],'relay_activated')
        payload=self.integration.transport.call.call_args.args[2]
        self.assertEqual(payload['liveness']['confirmed_frames'],3)
        self.assertNotIn('stream_proof',payload)
        self.assertFalse(self.m.sessions)
        self.frigate.live_frames.release_observation.assert_called_once_with('front')

    def test_bystander_can_be_present_without_receiving_event(self):
        s=self.trigger()
        for n in (1,2,3):self.frame(n,[self.face(n),self.face(n,[120,0,200,80],True)])
        self.assertTrue(s['st']['done'])

    def test_blocked_second_anchor_does_not_stall_ready_subject(self):
        s=self.trigger('ready');self.frame(1)
        blocked=Future()
        self.m.anchor_executor=SimpleNamespace(submit=lambda *args:blocked)
        other=self.trigger('blocked')
        self.frame(2);self.frame(3)
        self.assertTrue(s['st']['done'])
        self.assertIsNone(other['anchor'])
        self.assertEqual(other['anchor_attempts'],1)
        self.assertEqual(other['st']['stream_samples'],0)
        self.assertEqual(self.integration._queue.qsize(),1)

    def test_anchor_fetch_capacity_and_cancelled_result(self):
        futures=[]
        def submit(*args):
            future=Future();future.set_running_or_notify_cancel();futures.append(future)
            return future
        self.m.anchor_executor=SimpleNamespace(submit=submit)
        a=self.trigger('a');self.trigger('b');self.trigger('c');self.frame(1)
        self.assertEqual(len(futures),2)
        deadline=a['deadline'];self.m.finish(a,'event_ended')
        self.frame(2)
        self.assertEqual(len(futures),2) # Retiring fetch still consumes capacity.
        futures[0].set_result(np.zeros((100,100,3),np.uint8))
        self.frame(3)
        self.assertEqual(len(futures),3)
        self.assertEqual(a['deadline'],deadline)
        self.assertIsNone(a['anchor'])
        self.assertTrue(self.integration._queue.empty())

    def test_two_clear_subjects_have_independent_histories(self):
        self.frigate.association_frame.side_effect=lambda eid,camera:np.full((100,100,3),0 if eid=='a' else 99,np.uint8)
        self.engine.detect_faces=lambda image:([self.face(0)] if image[0,0,0]==0 else
            [self.face(0,other=True)] if image[0,0,0]==99 else self.faces)
        self.gallery.match_candidates.side_effect=lambda vector,**kwargs:([('alice','Alice',.9),('other','Other',.1)]
            if vector[0]>vector[1] else [('other','Other',.9),('alice','Alice',.1)])
        a=self.trigger('a');b=self.trigger('b')
        for n in (1,2,3):self.frame(n,[self.face(n),self.face(n,[120,0,200,80],True)])
        self.assertTrue(a['st']['done']);self.assertTrue(b['st']['done'])
        self.assertEqual(a['st']['stream_samples'],3);self.assertEqual(b['st']['stream_samples'],3)
        self.assertNotEqual(a['track'],b['track'])
        self.assertNotEqual(a['st']['best_person'],b['st']['best_person'])

    def test_duplicate_admission_precedes_detection(self):
        calls=[]
        def detect(reader,*,admit):
            record=dict(reader.frame_record());record['processing_age_ms']=0
            if not admit(record):record['processing_rejected']='duplicate_frame';return record,[]
            calls.append(record['sequence']);return record,self.faces
        self.engine.detect_frame_record=detect
        s=self.trigger();self.frame(1);self.frame(1)
        self.assertEqual(calls,[1]);self.assertEqual(s['st']['stream_samples'],1)

    def test_compute_time_does_not_reclassify_fresh_arrival(self):
        def detect(reader,*,admit):
            record=dict(reader.frame_record());record['processing_age_ms']=20
            self.assertTrue(admit(record))
            # Simulate a 1.5s detector call; evidence still has its original lifetime.
            record['arrived']-=1.5
            return record,self.faces
        self.engine.detect_frame_record=detect
        s=self.trigger()
        # The event began before the (back-dated) frame arrived: still valid evidence.
        s['started']-=2;s['wall_started']-=2
        self.frame(1)
        self.assertEqual(s['st']['stream_samples'],1)
        self.assertLess(s['st']['stream_deadline']-time.monotonic(),9)

    def test_preview_encodes_only_on_demand_and_failure(self):
        s=self.trigger();self.frame(1)
        initial=self.m.counters['preview_encodes']
        self.assertEqual(initial,1) # One anchor; no per-frame previews.
        self.frame(2)
        self.assertEqual(self.m.counters['preview_encodes'],initial)
        self.m.request_preview(s['eid']);self.frame(3)
        self.assertEqual(self.m.counters['preview_encodes'],initial+2)
        self.m.retain_preview(s,self.reader.record['image'],'live')
        self.assertEqual(self.m.counters['preview_encodes'],initial+2)
        self.m.preview_until=time.monotonic()-1
        self.m.retain_preview(s,self.reader.record['image'],'associated',self.face(1).bbox)
        self.assertEqual(self.m.counters['preview_encodes'],initial+2)

    def test_preview_error_never_changes_access_evidence(self):
        s=self.trigger();self.m.request_preview(s['eid'])
        with patch('app.stream_observation.cv2.imencode',side_effect=RuntimeError('codec')):
            for n in (1,2,3):self.frame(n)
        self.assertTrue(s['st']['done']);self.assertEqual(s['st']['stream_samples'],3)

    def test_cancel_during_detection_does_not_retain_raw_input(self):
        s=self.trigger()
        def detect(reader,*,admit):
            record=dict(reader.frame_record());record['processing_age_ms']=0
            self.assertTrue(admit(record))
            self.m.finish(s,'event_ended')
            return record,self.faces
        self.engine.detect_frame_record=detect
        self.frame(1)
        self.assertNotIn('front',self.m.last_images)
        self.assertNotIn('front',self.m.trackers)
        self.assertTrue(self.integration._queue.empty())

    def test_cancel_before_reader_admission_does_not_leak_lease(self):
        def url(camera):
            self.m.cancel_all('camera_disabled')
            return 'rtsp://frigate:8554/front'
        self.frigate._live_url=url
        self.assertIsNone(self.trigger())
        self.frigate.live_frames.acquire_observation.assert_not_called()

    def test_cancelled_session_does_not_schedule_anchor(self):
        s=self.trigger();self.m.finish(s,'event_ended')
        self.assertFalse(self.m._anchor(s))
        self.frigate.association_frame.assert_not_called()

    def test_face_detector_order_cannot_change_event_subject(self):
        s=self.trigger()
        for n in (1,2,3):
            faces=[self.face(n),self.face(n,[120,0,200,80],True)]
            self.frame(n,faces if n%2 else faces[::-1])
        self.assertTrue(s['st']['done'])
        self.assertEqual(s['st']['stream_samples'],3)

    def test_subject_leaves_bystander_cannot_complete_history(self):
        s=self.trigger();self.frame(1);self.frame(2)
        self.frame(3,[self.face(3,[120,0,200,80],True)])
        self.assertEqual(s['st']['stream_samples'],0)
        self.assertTrue(self.integration._queue.empty())

    def test_competing_events_do_not_both_bind_one_face(self):
        a=self.trigger('a');b=self.trigger('b')
        for n in (1,2,3):self.frame(n)
        self.assertEqual(a['st']['stream_samples'],0);self.assertEqual(b['st']['stream_samples'],0)
        self.assertTrue(self.integration._queue.empty())

    def test_overcrowding_rejects_instead_of_selecting_four(self):
        s=self.trigger();self.frame(1,[self.face(i) for i in range(5)])
        self.assertEqual(s['reason'],'overcrowded_frame')

    def pending_anchor(self):
        future = Future()
        self.m.anchor_executor = SimpleNamespace(submit=lambda *args: future)
        session = self.trigger()
        self.frame(1)
        self.assertIsNotNone(session.get('early_candidate'))
        self.p.liveness.analyze.assert_not_called()
        self.assertTrue(self.integration._queue.empty())
        return session, future

    def test_latest_early_face_consumed_once_after_anchor(self):
        session, future = self.pending_anchor()
        self.frame(2)
        self.assertEqual(session['early_candidate'][0]['sequence'], 2)
        future.set_result((self.face(0).normed_embedding, 'association_anchor_ready', True))
        self.m._step('front')
        self.m._step('front')  # Same sequence is still the reader's latest.
        self.assertEqual(session['st']['stream_samples'], 1)
        self.assertTrue(self.integration._queue.empty())
        self.frame(3)
        self.frame(4)
        self.assertEqual(session['st']['stream_samples'], 3)
        self.assertEqual(self.integration._queue.qsize(), 1)
        self.integration.transport.call.assert_not_called()

    def test_early_face_expires_before_matching(self):
        session, future = self.pending_anchor()
        session['early_candidate'][0]['arrived'] -= 2
        future.set_result((self.face(0).normed_embedding, 'association_anchor_ready', True))
        self.m._step('front')
        self.assertEqual(session['st']['stream_samples'], 0)
        self.p.liveness.analyze.assert_not_called()

    def test_generation_change_discards_early_face(self):
        session, future = self.pending_anchor()
        self.reader.generation += 1
        self.reader.record = None
        future.set_result((self.face(0).normed_embedding, 'association_anchor_ready', True))
        self.m._step('front')
        self.assertNotIn('early_candidate', session)
        self.p.liveness.analyze.assert_not_called()

    def test_second_event_or_second_face_drops_provisional_detection(self):
        session, future = self.pending_anchor()
        self.frame(2, [self.face(2), self.face(2, [120,0,200,80], True)])
        self.assertNotIn('early_candidate', session)
        self.frame(3)
        other = self.trigger('other')
        self.m.finish(other, 'event_ended')
        self.assertNotIn('early_candidate', session)
        future.set_result((self.face(0).normed_embedding, 'association_anchor_ready', True))
        self.m._step('front')
        self.p.liveness.analyze.assert_not_called()
        self.assertTrue(self.integration._queue.empty())

    def test_mismatched_early_face_cannot_start_history(self):
        session, future = self.pending_anchor()
        future.set_result((self.face(0, other=True).normed_embedding, 'association_anchor_ready', True))
        self.m._step('front')
        self.assertEqual(session['st']['stream_samples'], 0)
        self.p.liveness.analyze.assert_not_called()

    def test_delayed_anchor_retries_once_without_extending_deadline(self):
        self.frigate.association_frame.side_effect = [None, np.zeros((100,100,3),np.uint8)]
        session = self.trigger()
        deadline = session['deadline']
        self.frame(1)
        self.frame(2)
        self.assertEqual(self.frigate.association_frame.call_count,1)
        self.assertEqual(session['st']['stream_samples'],0)
        session['anchor_retry_at'] = time.monotonic() - 1
        for n in (3,4,5):self.frame(n)
        self.assertEqual(self.frigate.association_frame.call_count,2)
        self.assertEqual(session['deadline'],deadline)
        self.assertEqual(session['st']['stream_samples'],3)
        self.assertEqual(self.integration._queue.qsize(),1)
        self.integration.transport.call.assert_not_called()

    def test_ambiguous_anchor_waits_for_improvement_until_original_deadline(self):
        import app.stream_observation as observation
        s=self.trigger();self.engine.detect_faces=lambda _: [self.face(0),self.face(1)]
        self.frigate.association_frame.side_effect=[np.full((100,100,3),n,np.uint8) for n in range(9)]
        deadline=s['deadline']
        with patch.object(observation,'ANCHOR_REFRESH_INTERVAL',0):
            for n in range(1,10):
                s['anchor_retry_at']=0
                self.frame(n)
        self.assertIn('event-1',self.m.sessions)
        self.assertEqual(s['deadline'],deadline)
        self.assertTrue(self.integration._queue.empty())
        # A changed crop arrives later, with the same valid subject as the video.
        self.frigate.association_frame.return_value=np.full((100,100,3),200,np.uint8)
        self.frigate.association_frame.side_effect=None
        self.engine.detect_faces=lambda image: [self.face(0 if image[0,0,0]==200 else int(image[0,0,0]))]
        s['anchor_retry_at']=0
        for n in (10,11,12):self.frame(n)
        self.assertTrue(s['st']['done'])
        self.assertEqual(self.integration._queue.qsize(),1)
        self.assertEqual(s['deadline'],deadline)

    def test_unchanged_rejected_crop_is_not_inferred_again_and_still_expires(self):
        s=self.trigger()
        anchor_calls=[]
        def detect(image):
            if image[0,0,0]==0:
                anchor_calls.append(1)
                return []
            return [self.face(0)]
        self.engine.detect_faces=detect
        for n in range(1,12):
            s['anchor_retry_at']=0
            self.frame(n)
        self.assertEqual(len(anchor_calls),1)
        self.assertIn('event-1',self.m.sessions)
        s['deadline']=time.monotonic()-1
        self.m.tick()
        self.assertNotIn('event-1',self.m.sessions)
        self.assertTrue(self.integration._queue.empty())

    def test_reconnect_clears_evidence_and_keeps_deadline(self):
        s=self.trigger();deadline=s['deadline'];self.frame(1);self.frame(2)
        self.reader.generation=2;self.frame(3)
        self.assertEqual(s['st']['stream_samples'],1)
        self.assertEqual(s['deadline'],deadline);self.assertTrue(self.integration._queue.empty())

    def test_end_cancels_pending_delivery(self):
        self.confirmed();event=self.integration._queue.get_nowait();self.trigger(kind='end',end_time=time.time())
        self.assertEqual(self.integration.present(event)['state'],'blocked')
        self.integration.transport.call.assert_not_called()

    def test_profile_change_cancels_delivery(self):
        self.confirmed();event=self.integration._queue.get_nowait();self.profiles.set_enabled('front',False)
        self.assertEqual(self.integration.present(event)['state'],'blocked');self.integration.transport.call.assert_not_called()

    def test_evidence_expiry_at_delivery(self):
        s=self.confirmed();event=self.integration._queue.get_nowait();s['st']['stream_deadline']=time.monotonic()-1
        self.assertEqual(self.integration.present(event)['reason'],'evidence_expired');self.integration.transport.call.assert_not_called()

    def test_disconnected_reader_blocks_queued_delivery(self):
        self.confirmed();event=self.integration._queue.get_nowait();self.reader.record=None
        self.assertEqual(self.integration.present(event)['reason'],'stream_not_ready')
        self.integration.transport.call.assert_not_called()

    def test_clock_jump_blocks_delivery(self):
        s=self.confirmed();event=self.integration._queue.get_nowait();s['wall_started']-=3
        self.assertEqual(self.integration.present(event)['reason'],'clock_changed')

    def test_repeated_event_does_not_extend_deadline(self):
        s=self.trigger();deadline=s['deadline'];self.trigger(kind='update')
        self.assertEqual(s['deadline'],deadline)

    def test_duplicate_pixels_do_not_confirm(self):
        s=self.trigger();self.frame(1);self.frame(1);self.frame(1)
        self.assertEqual(s['st']['stream_samples'],1);self.assertTrue(self.integration._queue.empty())

    def test_duplicate_embedding_does_not_confirm(self):
        s=self.trigger()
        for n in (1,2,3):self.frame(n,[self.face(1)])
        self.assertEqual(s['st']['stream_samples'],1);self.assertTrue(self.integration._queue.empty())

    def test_wrong_identity_resets(self):
        s=self.trigger();self.frame(1);self.frame(2)
        self.gallery.match_candidates.return_value=[('other','Other',.9)]
        self.frame(3)
        self.assertEqual(s['st']['stream_samples'],1);self.assertTrue(self.integration._queue.empty())

    def test_crossing_implausible_motion_starts_fresh(self):
        s=self.trigger();self.frame(1);self.frame(2);self.frame(3,[self.face(3,[1000,0,1080,80])])
        self.assertEqual(s['st']['stream_samples'],1)

    def test_spoof_resets(self):
        s=self.trigger();self.frame(1);self.frame(2)
        self.p.liveness.analyze.return_value={'state':'spoof','live':False,'score':.1}
        self.frame(3);self.assertEqual(s['st']['stream_samples'],0)

    def test_no_trust_does_not_start_reader(self):
        self.profiles.update('front',min_face_px=24,role='entry',trust_local_video_network=False)
        self.assertIsNone(self.trigger());self.frigate.live_frames.acquire_observation.assert_not_called()

    def test_four_sessions_limit(self):
        for n in range(5):self.trigger('e'+str(n))
        self.assertEqual(len(self.m.sessions),4)
        self.assertEqual(self.m.completed[-1]['reason'],'session_capacity')

    def test_stricter_config_retained(self):
        self.p.liveness.required_frames=4;s=self.trigger()
        for n in (1,2,3):self.frame(n)
        self.assertFalse(s['st']['done']);self.frame(4);self.assertTrue(s['st']['done'])

    def test_stale_arrival_not_used(self):
        s=self.trigger();self.frame(1);self.reader.record['arrived']-=2
        self.reader.record['sequence']=2;self.m._step('front')
        self.assertEqual(s['st']['stream_samples'],1)

    def test_diagnostics_do_not_cancel_active_session(self):
        from app.decode_diagnostics import blockers
        s=self.trigger();self.assertEqual(blockers(self.p,'front'),[])
        self.frame(1);self.assertEqual(s['st']['stream_samples'],1)

    def test_overlap_resets_affected_evidence(self):
        s=self.trigger();self.frame(1);self.frame(2)
        self.frame(3,[self.face(3),self.face(3,[40,0,120,80],True)])
        self.assertEqual(s['st']['stream_samples'],0)
        self.assertEqual(s['reason'],'overlap_or_crossing')

    def test_reconnect_after_confirmation_blocks_delivery(self):
        self.confirmed();event=self.integration._queue.get_nowait();self.reader.generation+=1
        self.assertEqual(self.integration.present(event)['reason'],'stream_association_changed')
        self.integration.transport.call.assert_not_called()

    def test_uncertain_post_only_polls_no_repost(self):
        self.confirmed();event=self.integration._queue.get_nowait()
        self.integration.transport.call.side_effect=[TimeoutError(),{'status':'relay_activated'}]
        self.assertEqual(self.integration.present(event)['state'],'relay_activated')
        methods=[call.args[0] for call in self.integration.transport.call.call_args_list]
        self.assertEqual(methods,['POST','GET'])

    def test_repeat_delivery_cannot_activate_twice(self):
        self.confirmed();event=self.integration._queue.get_nowait()
        self.integration.present(event);self.integration.present(event)
        self.assertEqual(self.integration.transport.call.call_count,1)

    def test_mapping_change_blocks_delivery(self):
        self.confirmed();event=self.integration._queue.get_nowait()
        self.integration.config['cameras']['front']='changed'
        self.assertEqual(self.integration.present(event)['reason'],'camera_reassigned')
        self.integration.transport.call.assert_not_called()

    def test_first_qualifying_frame_deadline_never_extended(self):
        s=self.trigger();self.frame(1);deadline=s['st']['stream_deadline']
        self.frame(2);self.frame(3)
        self.assertEqual(s['st']['stream_deadline'],deadline)

    def test_mqtt_disconnect_clears_all_evidence(self):
        s=self.trigger();self.frame(1)
        self.p._on_message(None,None,SimpleNamespace(topic='frigate/available',payload=b'offline',retain=False))
        self.assertFalse(self.m.sessions)
        self.assertEqual(self.m.completed[-1]['reason'],'frigate_offline')

    def test_preview_private_and_excluded_from_report(self):
        s=self.trigger();self.frame(1)
        self.assertIsInstance(self.m.preview(s['eid'],'anchor'),bytes)
        self.assertNotIn('"image":',json.dumps(self.m.report()))
        self.assertNotIn('"embedding":',json.dumps(self.m.report()))
        self.m.previews[s['eid']]['updated']-=181
        self.assertIsNone(self.m.preview(s['eid'],'anchor'))

    def test_direct_mode_uses_only_saved_validated_source(self):
        url='rtsp://test:test-secret@10.0.0.100:554/camera'
        self.profiles.update('front',min_face_px=24,role='entry',observation_source='direct_rtsp',direct_rtsp_url=url)
        self.trigger()
        self.frigate.live_frames.acquire_observation.assert_called_once_with('front',url)
        self.assertNotIn('test-secret',json.dumps(self.m.report()))

    def test_database_delay_cannot_extend_evidence(self):
        s=self.confirmed();event=self.integration._queue.get_nowait()
        original=self.integration.journal.reserve
        def delayed(*args,**kwargs):
            # 7.6.11: the request journal is slow; the evidence runs out meanwhile.
            result=original(*args,**kwargs)
            s['st']['stream_deadline']=time.monotonic()-1
            return result
        with patch.object(self.integration.journal,'reserve',delayed):
            self.assertEqual(self.integration.present(event)['state'],'blocked')
        self.integration.transport.call.assert_not_called()

    def test_direct_secret_masked_retained_and_explicitly_cleared(self):
        secret='rtsp://test:private-secret@10.0.0.100:554/camera'
        self.profiles.update('front',min_face_px=24,role='entry',observation_source='direct_rtsp',direct_rtsp_url=secret)
        self.assertNotIn(secret,json.dumps(self.profiles.all()))
        self.profiles.update('front',min_face_px=24,role='entry')
        self.assertEqual(self.profiles.observation_config('front')[1],secret)
        self.profiles.update('front',min_face_px=24,role='entry',observation_source='snapshots',clear_direct_rtsp=True)
        self.assertEqual(self.profiles.observation_config('front')[1],'')

    def test_legacy_default(self):
        self.assertEqual(self.profiles.get('old')['observation_source'],'snapshots')
        self.assertFalse(self.profiles.get('old')['trust_local_video_network'])

    def test_model_error_retries_identical_anchor_within_original_window(self):
        original = self.engine.detect_faces
        def detect(image):
            if image[0, 0, 0] == 0 and self.frigate.association_frame.call_count == 1:
                raise RuntimeError("model busy")
            return original(image)
        self.engine.detect_faces = detect
        session = self.trigger()
        deadline = session['deadline']
        self.frame(1)
        self.assertIs(self.m.sessions.get('event-1'), session)
        self.assertTrue(any(item.get('reason') == 'anchor_processing_failed' for item in session['timeline']))
        session['anchor_retry_at'] = 0
        for n in (2, 3, 4, 5): self.frame(n)
        self.assertEqual(session['deadline'], deadline)
        self.assertEqual(self.integration._queue.qsize(), 1)

    def test_reader_capacity_retries_without_new_event_or_extended_deadline(self):
        acquire = self.frigate.live_frames.acquire_observation
        acquire.side_effect = [None, self.reader]
        session = self.trigger()
        self.assertIsNotNone(session)
        deadline = session['deadline']
        session['reader_retry_at'] = 0
        for n in (1, 2, 3): self.frame(n)
        self.assertEqual(acquire.call_count, 2)
        self.assertEqual(session['deadline'], deadline)
        self.assertEqual(self.integration._queue.qsize(), 1)

    def test_three_live_unmatched_samples_survive_as_unknown_review(self):
        self.gallery.match_candidates.return_value = []
        self.gallery.save_unknown = Mock(return_value='review')
        self.p.clip_analysis = self.p.hires_enroll = False
        session = self.trigger()
        for n in (1, 2, 3): self.frame(n)
        self.assertEqual(session['st']['stream_samples'], 0)
        self.trigger(kind='end')
        self.p._finalize_events(now=time.time()+10)
        self.gallery.save_unknown.assert_called_once()
        crop, _, metadata = self.gallery.save_unknown.call_args.args
        self.assertTrue(crop.size)
        self.assertEqual(metadata['decision'], 'unknown')
        self.assertTrue(self.integration._queue.empty())

    def test_camera_identity_published_once_while_access_waits_for_its_own_proof(self):
        session = self.trigger()
        self.frame(1); self.frame(2)
        self.assertEqual(session['st']['best_person'], 'Alice')
        self.assertTrue(self.integration._queue.empty())
        self.frame(3)
        self.assertEqual(self.integration._queue.qsize(), 1)
        self.p._publish_recognition.assert_called_once()

    def test_unbound_camera_face_has_its_own_id_and_no_access(self):
        session = self.trigger()
        for n in (1, 2, 3, 4):
            self.frame(n, [self.face(n, other=True)])
        self.p._publish_recognition.assert_called_once()
        eid, state, name, _ = self.p._publish_recognition.call_args.args
        self.assertNotEqual(eid, session['eid'])
        self.assertTrue(state['continuous_sighting'])
        self.assertEqual(name, 'Alice')
        self.assertIsNone(session['st']['best_person'])
        self.assertTrue(self.integration._queue.empty())

    def test_fresh_update_can_reobserve_without_reusing_expired_samples(self):
        first = self.trigger()
        self.frame(1)
        first['deadline'] = time.monotonic()-1
        self.m.tick()
        self.assertIsNone(self.trigger(kind='update', frame_time=time.time()-45))
        second = self.trigger(kind='update', frame_time=time.time(), box=[0, 0, 80, 80])
        self.assertIsNotNone(second)
        self.assertNotEqual(first['token'], second['token'])
        self.frame(2); self.frame(3)
        self.assertTrue(self.integration._queue.empty())
        self.frame(4)
        self.assertEqual(self.integration._queue.qsize(), 1)
        self.m.finish(second, 'observation_expired')
        self.assertIsNone(self.trigger(kind='update', frame_time=time.time(), box=[0, 0, 80, 80]))

    def test_archival_event_crop_and_matching_clip_recognize_without_access(self):
        session = self.trigger()
        self.trigger(kind='end')
        self.frigate.event = Mock(return_value={'id':session['eid'],'camera':'front','label':'person','end_time':time.time(),
                                                'data':{'type':'object','box':[.1,.2,.5,.7]}})
        self.frigate.archived_person_crop = Mock(return_value=np.zeros((100,100,3), np.uint8))
        tracked = self.face(2)
        self.p.clip_analyzer.analyze = Mock(return_value=[SimpleNamespace(
            face=tracked, frame=np.ones((100,100,3), np.uint8), frame_index=1, quality=self.m._quality())])
        self.p._finalize_events(now=time.time()+10)
        self.assertFalse(self.p.clip_queue.empty())
        self.p._work_once(self.p.clip_queue)
        self.assertEqual(session['st']['best_person'], 'Alice')
        self.assertTrue(self.p.clip_analyzer.analyze.call_args.kwargs['subject_only'])
        self.frigate.archived_person_crop.assert_called_once_with(session['eid'], [.1,.2,.5,.7])
        self.assertTrue(self.integration._queue.empty())

    def test_box_rejection_explains_effective_geometry(self):
        self.p.box_association = True
        self.frigate.detect_size = lambda _: (200, 100)
        self.trigger(box=[0,0,100,100], frame_time=time.time())
        with patch('app.stream_observation.capture_emit') as emit:
            self.frame(1, [self.face(1, other=True)])
        rows = [call.kwargs for call in emit.call_args_list if call.args[3] == 'association_box']
        self.assertTrue(any(row.get('reason') == 'box_aspect_ratio_mismatch'
                            and row.get('detect_width') == 200 and row.get('image_width') == 100 for row in rows))
        self.assertTrue(self.integration._queue.empty())

    def test_false_positive_update_cancels_existing_access_evidence(self):
        session = self.trigger()
        self.frame(1); self.frame(2)
        self.trigger(kind='update', false_positive=True)
        self.frame(3)
        self.assertNotIn(session['eid'], self.m.sessions)
        self.assertTrue(self.integration._queue.empty())

    def test_fresh_frame_time_without_box_can_restart_observation(self):
        first = self.trigger()
        self.m.finish(first, 'observation_expired')
        self.assertIsNotNone(self.trigger(kind='update', frame_time=time.time()))

    def test_frigate_end_received_without_start_can_recover_archive_only(self):
        self.trigger(kind='end', end_time=time.time())
        st = self.p.events.get('event-1')
        self.assertIsNotNone(st)
        self.assertTrue(st['ended'])
        self.assertTrue(st['stream_observation'])
        self.assertFalse(st['clip_analyzed'])
        self.frigate.live_frames.acquire_observation.assert_not_called()
        self.assertTrue(self.integration._queue.empty())

    def test_mismatched_archive_metadata_never_reaches_gallery(self):
        session = self.trigger()
        self.trigger(kind='end')
        self.frigate.event = Mock(return_value={'id': session['eid'], 'camera':'other', 'label':'person', 'end_time':time.time()})
        self.frigate.snapshot = Mock()
        self.p._process_clip(session['eid'])
        self.gallery.match_candidates.assert_not_called()
        self.frigate.snapshot.assert_not_called()
        self.assertTrue(self.integration._queue.empty())

    def test_same_event_cannot_submit_another_identity_after_initial_recognition(self):
        session = self.trigger()
        self.frame(1); self.frame(2)
        self.gallery.match_candidates.return_value = [('other','Other',.95)]
        for n in (3,4,5):self.frame(n)
        self.assertEqual(session['st']['best_person'], 'Alice')
        self.assertTrue(self.integration._queue.empty())

    def test_advisory_camera_recognizes_a_small_face_without_access_or_pad(self):
        self.p.liveness.analyze.return_value = {'state':'insufficient', 'live':None, 'face_px':48}
        session = self.trigger()
        for n in (1,2,3):self.frame(n, [self.face(n, bbox=[0,0,48,48])])
        self.assertEqual(session['st']['best_person'], 'Alice')
        self.assertEqual(session['st']['stream_samples'], 0)
        self.assertTrue(self.integration._queue.empty())

    def test_unknown_review_uses_normal_gallery_when_access_liveness_is_absent(self):
        self.p.liveness = None
        self.gallery.match_candidates.return_value = []
        session = self.trigger()
        self.frame(1)
        self.assertIsNotNone(session['st']['best_unknown'])
        self.assertTrue(self.integration._queue.empty())

    def test_terminal_anchor_rejection_still_allows_only_local_recognition(self):
        self.p.box_association = True
        self.frigate.detect_size = lambda _: (100,100)
        session = self.trigger(box=[0,0,100,100], frame_time=time.time())
        with patch('app.stream_observation.fetch_anchor', return_value=(None, 'crop_not_active')):
            for n in (1,2,3): self.frame(n)
        self.assertIsNone(session['st']['best_person'])
        self.p._publish_recognition.assert_called_once()
        self.assertNotEqual(self.p._publish_recognition.call_args.args[0], session['eid'])
        self.assertTrue(self.integration._queue.empty())

    def test_box_delivery_invalid_after_another_event_appears_even_if_it_ends(self):
        self.p.box_association = True
        self.frigate.detect_size = lambda _: (100,100)
        self.trigger(box=[0,0,100,100], frame_time=time.time())
        for n in (1,2,3):self.frame(n, [self.face(n, other=True)])
        event = self.integration._queue.get_nowait()
        self.trigger('another')
        self.trigger('another', kind='end')
        self.assertEqual(self.integration.present(event)['state'], 'blocked')
        self.integration.transport.call.assert_not_called()

    def test_guest_evaluation_only_after_three_distinct_attributed_samples(self):
        self.p.guest_access = SimpleNamespace(threshold=.75, margin=.1,
            candidates=lambda *args, **kwargs: [('guest:visit','Visitor',.99)],
            evaluate=Mock(return_value={'authorized':False}))
        self.gallery.match_candidates.return_value = []
        self.trigger()
        self.frame(1); self.frame(2)
        self.p.guest_access.evaluate.assert_not_called()
        self.frame(3)
        self.p.guest_access.evaluate.assert_called_once()
        self.assertFalse(self.p.guest_access.evaluate.call_args.kwargs['second_factor'])

    def test_archive_restart_preserves_subject_only_job_and_event_end(self):
        from app.audit import AuditStore
        self.p.audit = AuditStore(self.root/'event-review.db')
        self.trigger(); self.trigger(kind='end')
        self.p._finalize_events(now=time.time()+10)
        self.p.events.clear()
        self.p._queued_jobs.clear()
        self.p.clip_queue.get_nowait()
        self.profiles.update('front', min_face_px=24, role='entry', observation_source='snapshots')
        self.p._dispatch_pending_jobs()
        st = self.p.events['event-1']
        self.assertTrue(st.get('stream_observation'))
        self.assertTrue(st['ended'])
        self.frigate.event = Mock(return_value={'id':'event-1','label':'person','camera':'other','end_time':time.time()})
        self.p.clip_analyzer.analyze = Mock()
        self.p._work_once(self.p.clip_queue)
        self.p.clip_analyzer.analyze.assert_not_called()
        self.assertTrue(self.integration._queue.empty())

    def test_archival_metadata_outage_retries_before_no_face(self):
        from app.media_errors import ClipNotReady
        session = self.trigger()
        self.trigger(kind='end')
        self.frigate.event = Mock(return_value=None)
        with self.assertRaises(ClipNotReady): self.p._process_clip(session['eid'])
        self.assertFalse(session['st']['clip_analyzed'])

    def test_archival_manual_false_positive_and_missing_box_cannot_label_an_event(self):
        session = self.trigger()
        self.trigger(kind='end')
        base = {'id':session['eid'], 'camera':'front','label':'person','end_time':time.time()}
        self.frigate.archived_person_crop = Mock()
        self.frigate.snapshot = Mock()
        for delta in ({'data':{'type':'api','box':[0,0,1,1]}}, {'data':{'type':'object'}},
                      {'false_positive':True, 'data':{'type':'object','box':[0,0,1,1]}}):
            self.frigate.event = Mock(return_value={**base, **delta})
            self.p._process_clip(session['eid'])
        self.frigate.archived_person_crop.assert_not_called()
        self.frigate.snapshot.assert_not_called()
        self.gallery.match_candidates.assert_not_called()

    def test_canonical_end_recovers_expired_session_even_when_mqtt_offline(self):
        first = self.trigger()
        self.m.finish(first, 'observation_expired')
        self.m.set_online(False)
        ended = time.time()-1
        self.p._polled_event({'id':'event-1','label':'person','camera':'front','end_time':ended})
        self.assertEqual(first['st']['end_time'], ended)
        self.assertFalse(first['st']['clip_analyzed'])
        self.assertFalse(self.m.sessions)
        self.assertTrue(self.integration._queue.empty())

    def test_empty_observed_frame_retires_the_local_encounter_after_absence(self):
        self.trigger()
        self.frame(1,[self.face(1,other=True)])
        track, = self.m.camera_sightings['front']
        self.m.trackers['front'].absence_seconds = 0
        self.frame(2, [])
        self.assertIn(track, self.p.events)
        self.frame(3,[self.face(3,other=True)])
        self.assertNotIn(track, self.m.camera_sightings['front'])

    def test_required_inconclusive_pad_preserves_unknown_review_without_access(self):
        self.profiles.update('front',min_face_px=24,role='entry',liveness_mode='required')
        self.gallery.match_candidates.return_value = []
        self.p.liveness.analyze.return_value = {'state':'insufficient','live':None,'score':None}
        s = self.trigger()
        for n in (1,2,3):self.frame(n)
        self.assertEqual((s['st'].get('best_unknown') or {}).get('decision'), 'unknown')
        self.assertFalse(s['st']['liveness']['confirmed'])
        self.assertTrue(self.integration._queue.empty())

    def test_access_score_and_margin_come_only_from_distinct_qualified_samples(self):
        self.trigger()
        self.p.liveness.analyze.return_value = {'state':'insufficient','live':None,'score':None}
        self.gallery.match_candidates.return_value = [('alice','Alice',.99),('x','X',.01)]
        self.frame(1); self.frame(2)
        self.p.liveness.analyze.return_value = {'state':'live','live':True,'score':.9}
        self.gallery.match_candidates.return_value = [('alice','Alice',.62),('x','X',.44)]
        for n in (3,4,5):self.frame(n)
        event = self.integration._queue.get_nowait()
        self.assertAlmostEqual(event['score'], .62)

    def test_unbound_small_unknown_is_reviewable_in_required_mode(self):
        self.profiles.update('front',min_face_px=24,role='entry',liveness_mode='required')
        self.gallery.match_candidates.return_value = []
        self.p.liveness.analyze.return_value = {'state':'insufficient','live':None,'score':None}
        self.trigger()
        self.frame(1, [self.face(1,other=True)])
        state, = self.m.camera_sightings['front'].values()
        self.assertEqual((state.get('best_unknown') or {}).get('decision'), 'unknown')
        self.assertTrue(self.integration._queue.empty())

    def test_unbound_known_cannot_publish_when_required_pad_service_is_missing(self):
        self.profiles.update('front',min_face_px=24,role='entry',liveness_mode='required')
        self.p.liveness = None
        self.trigger()
        for n in (1,2,3):self.frame(n, [self.face(n,other=True)])
        self.p._publish_recognition.assert_not_called()
        self.assertTrue(self.integration._queue.empty())

    def test_clean_archive_crop_maps_relative_width_height_on_png_fallback(self):
        from contextlib import nullcontext
        import cv2
        image = np.arange(80*100*3, dtype=np.uint8).reshape(80,100,3)
        encoded = cv2.imencode('.png', image)[1].tobytes()
        request = Mock(side_effect=[nullcontext(SimpleNamespace(status_code=404)),
                                    nullcontext(SimpleNamespace(status_code=200, content=encoded))])
        client = SimpleNamespace(request=request)
        crop = FrigateAPI.archived_person_crop(client, 'person-id', [.25,.25,.5,.5])
        np.testing.assert_array_equal(crop, image[20:60,25:75])
        self.assertEqual([c.args[1].split('/')[-1] for c in request.call_args_list],
                         ['snapshot-clean.webp','snapshot-clean.png'])
        self.assertIsNone(FrigateAPI.archived_person_crop(client, 'person-id', [.6,.3,.6,.5]))

    def test_missed_end_can_recover_archive_at_final_expiration(self):
        s = self.trigger()
        self.m.finish(s,'observation_expired')
        self.p._finalize_events(now=time.time()+601)
        self.assertEqual(self.p.clip_queue.get_nowait()['kind'], 'stream_archive')
        self.assertTrue(self.integration._queue.empty())

    def test_first_fresh_update_after_deadline_can_restart_before_scheduler_tick(self):
        first = self.trigger()
        first['deadline'] = time.monotonic()-1
        second = self.trigger(kind='update',frame_time=time.time()-.1)
        self.assertIsNotNone(second)
        self.assertNotEqual(first['token'], second['token'])
        self.assertTrue(self.integration._queue.empty())

    def test_stream_unknown_keeps_attributed_crop_through_review_enrollment(self):
        self.p.hires_enroll = True
        self.p.clip_analysis = False
        self.gallery.match_candidates.return_value = []
        self.gallery.save_unknown = Mock(return_value='review')
        self.trigger(); self.frame(1); self.trigger(kind='end')
        with patch('app.mqtt_listener.upgrade_face',return_value=None) as upgrade:
            self.p._finalize_events(now=time.time()+10)
        upgrade.assert_not_called()
        self.gallery.save_unknown.assert_called_once()

    def test_verified_live_reference_guides_clip_when_clean_copy_is_absent(self):
        s = self.trigger()
        self.frame(1)
        self.trigger(kind='end')
        self.frigate.event = Mock(return_value={'id':s['eid'],'camera':'front','label':'person','end_time':time.time(),
                                                'data':{'type':'object','box':[.1,.2,.5,.7]}})
        self.frigate.archived_person_crop = Mock(return_value=None)
        sample = lambda n: SimpleNamespace(face=self.face(n), frame=np.full((100,100,3), n, np.uint8),
                                            frame_index=n,quality=self.m._quality())
        self.p.clip_analyzer.analyze = Mock(return_value=[sample(2), sample(3)])
        self.p._process_clip(s['eid'])
        self.assertEqual(s['st']['best_person'], 'Alice')
        self.assertEqual(s['st']['final_decision'].confirmations, 2)
        self.assertTrue(self.p.clip_analyzer.analyze.call_args.kwargs['subject_only'])
        self.assertTrue(self.integration._queue.empty())

    def test_verified_event_end_during_anchor_refresh_revokes_lease(self):
        s = self.trigger()
        self.frame(1, [self.face(1, other=True)])
        s['anchor_next_refresh'] = 0
        with patch('app.stream_observation.fetch_anchor',return_value=(None,'event_ended')):
            self.frame(2)
        self.assertNotIn(s['eid'], self.m.sessions)
        self.assertFalse(s['st']['clip_analyzed'])
        self.assertTrue(self.integration._queue.empty())

    def test_walk_records_ordinary_identity_with_frame_arrival_before_access_proof(self):
        self.p.setup_walk_test = Mock()
        self.p.setup_walk_test.active.return_value = True
        self.p.liveness.analyze.return_value = {'state':'insufficient','live':None,'score':None}
        s = self.trigger()
        self.frame(1); self.frame(2)
        record = self.p.setup_walk_test.record_recognition
        record.assert_called_once()
        self.assertEqual(record.call_args.args[0], s['eid'])
        self.assertEqual(record.call_args.kwargs['source'], 'bounded_local_stream')
        self.assertAlmostEqual(record.call_args.kwargs['observed_at'],
                               s['wall_started']+self.reader.record['arrived']-s['started'], places=4)
        self.assertFalse(s['st']['liveness']['confirmed'])
        self.assertTrue(self.integration._queue.empty())

    @patch('app.stream_observation.time.time', return_value=1000.)
    @patch('app.stream_observation.time.monotonic', return_value=100.)
    def test_stopped_walk_encounter_remains_dry_after_rearm_but_next_event_can_submit(self, _monotonic, wall):
        from app.setup_wizard import WalkTest
        # Lifecycle assertions must not depend on independently quantized OS clocks.
        walk = self.p.setup_walk_test = WalkTest(clock=wall)
        run = walk.start('front')
        self.integration.enqueue = Mock(wraps=self.integration.enqueue)
        self.p.guest_access = SimpleNamespace(threshold=.75, margin=.1,
            candidates=lambda *args, **kwargs: [('guest:visit','Visitor',.99)],
            evaluate=Mock(return_value={'authorized':False}))
        self.gallery.match_candidates.return_value = []
        s = self.trigger()
        self.frame(1); self.frame(2)
        self.assertEqual(len(walk.status()['results']), 1)
        walk.stop('front',run['started_at'])
        self.m.finish(s, 'observation_expired')
        self.trigger(kind='update',frame_time=time.time())
        for n in (3,4,5):self.frame(n)
        self.assertTrue(self.integration._queue.empty())
        self.integration.enqueue.assert_not_called()
        self.p.guest_access.evaluate.assert_not_called()
        self.trigger(kind='end')
        self.p.guest_access = None
        self.gallery.match_candidates.return_value = [('alice','Alice',.93)]
        self.trigger('new-encounter')
        for n in (6,7,8):self.frame(n)
        self.assertEqual(self.integration._queue.qsize(), 1)

    def test_walk_result_clock_pair_excludes_session_initialization_delay(self):
        from app.setup_wizard import WalkTest
        clock = {'wall': 1000., 'mono': 100.}
        walk = self.p.setup_walk_test = WalkTest(clock=lambda: clock['wall'])
        original = self.p._new_event_state

        def initialize(*args, **kwargs):
            state = original(*args, **kwargs)
            clock['wall'] += .2
            clock['mono'] += .2
            return state

        with patch('app.stream_observation.time.time', side_effect=lambda: clock['wall']), \
             patch('app.stream_observation.time.monotonic', side_effect=lambda: clock['mono']), \
             patch.object(self.p, '_new_event_state', side_effect=initialize):
            walk.start('front')
            session = self.trigger()
            self.frame(1)
            clock['wall'] += .05
            clock['mono'] += .05
            self.frame(2)
            self.assertEqual(len(walk.status()['results']), 1)
            self.assertAlmostEqual(session['st']['walk_sample_at'], clock['wall'])
            self.assertTrue(self.integration._queue.empty())

    def client(self):
        from fastapi.testclient import TestClient
        from app.webui import build_app
        processor=SimpleNamespace(frigate=self.frigate,cameras={'front'},audit=None,camera_profiles=self.profiles,
                                  min_face_px=24,min_face_quality=.3,engine=self.engine)
        return TestClient(build_app({'faceid':{'auth':{}}},self.engine,self.gallery,processor,self.root,self.root))

    def test_unchanged_source_fields_preserve_existing_settings_save(self):
        response=self.client().post('/api/cameras/legacy/profile',json={'min_face_px':24,'role':'entry',
            'observation_source':'snapshots','trust_local_video_network':False})
        self.assertEqual(response.status_code,200,response.text)

    def test_camera_api_requires_verified_admin_for_stream_settings(self):
        client=self.client()
        response=client.post('/api/cameras/front/profile',json={'min_face_px':24,'role':'entry','observation_source':'direct_rtsp','direct_rtsp_url':'rtsp://user:private-secret@10.0.0.100/x'})
        self.assertEqual(response.status_code,403)
        self.assertNotIn('private-secret',response.text)

    def test_camera_api_validation_never_echoes_credentials(self):
        response=self.client().post('/api/cameras/front/profile',json={'min_face_px':'bad','role':'entry','direct_rtsp_url':'rtsp://user:private-secret@10.0.0.100/x'})
        self.assertEqual(response.status_code,422)
        self.assertNotIn('private-secret',response.text)

    def test_camera_api_masked_success(self):
        from unittest.mock import AsyncMock
        with patch('app.access1_admin.require_pairing_admin',new=AsyncMock(return_value='admin')):
            response=self.client().post('/api/cameras/front/profile',json={'min_face_px':24,'role':'entry','observation_source':'direct_rtsp','direct_rtsp_url':'rtsp://user:private-secret@10.0.0.100/x'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertNotIn('private-secret',response.text)
        self.assertTrue(response.json()['profile']['direct_rtsp_configured'])

    def test_unsafe_urls_rejected_without_echo(self):
        for url in ('http://secret@10.0.0.1/x','rtsp://secret@127.0.0.1/x','rtsp://secret@8.8.8.8/x','rtsp://secret@camera.local/x'):
            with self.assertRaises(ValueError) as caught:self.profiles.update('front',min_face_px=24,role='entry',direct_rtsp_url=url)
            self.assertNotIn('secret',str(caught.exception))


class ReaderTests(unittest.TestCase):
    def test_observation_lease_survives_regular_sync_and_releases(self):
        with patch.object(LiveFrameReader,'start'):
            pool=LiveFramePool();r=pool.acquire_observation('front','rtsp://one')
            pool.sync({});self.assertIs(pool.readers['front'],r)
            pool.release_observation('front');self.assertNotIn('front',pool.readers)

    def test_two_reader_cap_includes_retiring_threads(self):
        with patch.object(LiveFrameReader,'start'):
            pool=LiveFramePool();a=pool.acquire_observation('a','a');b=pool.acquire_observation('b','b')
            a.thread=SimpleNamespace(is_alive=lambda:True)
            pool.release_observation('a')
            self.assertIsNone(pool.acquire_observation('c','c'))

    def test_repeated_and_backward_pts_rejected(self):
        r=LiveFrameReader('private')
        self.assertTrue(r.accept_position(1000,10,0))
        self.assertFalse(r.accept_position(1000,10.1,0));self.assertFalse(r.accept_position(900,10.2,0))
        self.assertFalse(r.accept_position(1100,11,0))

    def test_stale_frame_record_not_returned(self):
        r=LiveFrameReader('private');r.state='streaming';r.decoded={'arrived':time.monotonic()-2}
        self.assertIsNone(r.frame_record())


if __name__=='__main__':unittest.main()
