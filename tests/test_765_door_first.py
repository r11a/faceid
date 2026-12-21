"""7.6.5: a door camera recognizes at two samples, asks Access1 at three, and saves afterwards."""
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app.mqtt_listener as listener
from door_pool import use_doors
from app.audit import AuditStore
from app.mqtt_listener import EventProcessor
import test_stream_observation as stream_tests

NOT_LIVE = {"state": "spoof", "live": False, "score": .1, "face_px": 80}


class DoorFirstTests(unittest.TestCase):
    def setUp(self):
        self.h = stream_tests.StreamTests("test_bystander_can_be_present_without_receiving_event")
        self.h.setUp(); self.addCleanup(self.h.doCleanups)
        self.p, self.m, self.integration = self.h.p, self.h.m, self.h.integration
        self.p.audit = AuditStore(self.h.root / "events.db")
        self.p._publish_notification = EventProcessor._publish_notification.__get__(self.p)
        self.p._publish_recognition = EventProcessor._publish_recognition.__get__(self.p)
        self.p.dispatcher = None
        self.p.client = Mock(); self.p.client.publish.return_value = SimpleNamespace(rc=0)
        self.order = []
        enqueue = self.integration.enqueue

        def asked(event):
            self.order.append("access1")
            gate = enqueue(event)
            if gate is not None:
                gate.set()
            return gate
        self.integration.enqueue = asked
        save = self.p.audit.save_evidence
        self.p.audit.save_evidence = lambda *a, **k: (self.order.append("picture"), save(*a, **k))[1]
        self.addCleanup(self.stop_records)

    def stop_records(self):
        writer = self.p.__dict__.pop("_records_executor", None)
        if writer is not None:
            writer.shutdown(wait=True)

    def run_sampler(self):
        self.p._schedule_live_jobs()
        self.stop_records()

    def topics(self):
        return [call.args[0] for call in self.p.client.publish.call_args_list]

    def row(self, eid="event-1"):
        detail = self.p.audit.event_detail(eid)
        return detail["event"], [item["status"] for item in detail["observations"]]

    def finalize(self, s):
        s["st"]["last_try"] = 0
        with patch.object(self.p, "_post_event"):
            self.p._finalize_events()

    def test_access1_is_asked_before_the_recognition_is_saved(self):
        s = self.h.trigger()
        self.h.frame(1); self.h.frame(2)
        st = s["st"]
        self.assertEqual(st["best_person"], "Alice")       # two samples name the person
        self.assertFalse(st["done"])
        self.assertEqual(self.order, [])                   # nothing slow before the third sample
        self.assertEqual(self.topics(), [])
        self.h.frame(3)
        self.assertEqual(self.order[:2], ["access1", "picture"])
        self.assertTrue(st["done"] and st["access_submitted"])
        self.assertIn("faceid/v1/recognitions", self.topics())
        event, statuses = self.row()
        self.assertEqual((event["status"], event["person"], event["confirmations"]), ("recognized", "Alice", 2))
        self.assertEqual(self.integration._queue.get_nowait()["liveness_frames"], 3)
        s["st"]["ended"] = True
        self.finalize(s)
        self.assertEqual(self.topics().count("faceid/v1/recognitions"), 1)
        self.assertNotIn("door_request_not_sent", self.row()[1])

    def test_slow_saving_no_longer_delays_the_door_request(self):
        asked, saving = [], []
        self.p.audit.save_evidence = lambda *a, **k: (saving.append(time.monotonic()), time.sleep(.6))
        s = self.h.trigger()
        enqueue = self.integration.enqueue
        self.integration.enqueue = lambda event: asked.append(time.monotonic()) or enqueue(event)
        for n in (1, 2, 3):
            self.h.frame(n)
        self.assertTrue(s["st"]["done"])
        self.assertLess(asked[0], saving[0])

    def test_without_a_third_live_sample_the_person_is_still_recorded_and_announced(self):
        s = self.h.trigger()
        self.h.frame(1); self.h.frame(2)
        self.run_sampler()
        self.assertEqual(self.row()[0]["status"], "processing")   # still inside the hold
        self.p.liveness.analyze.return_value = NOT_LIVE
        self.h.frame(3)
        s["st"]["records_due"] = time.monotonic()
        self.run_sampler()
        event, statuses = self.row()
        self.assertEqual((event["status"], event["person"]), ("recognized", "Alice"))
        self.assertIn("faceid/v1/recognitions", self.topics())
        self.assertNotIn("access1", self.order)
        self.assertFalse(s["st"]["done"])                  # the door can still be asked
        self.p.liveness.analyze.return_value = {"state": "live", "live": True, "score": .9, "face_px": 80}
        for n in (4, 5):                                   # a rejected sample restarts the live count
            self.h.frame(n)
        self.assertNotIn("access1", self.order)
        self.h.frame(6)
        self.assertIn("access1", self.order)
        self.assertEqual(self.topics().count("faceid/v1/recognitions"), 1)

    def test_a_person_who_leaves_early_is_saved_with_the_reason_no_request_was_sent(self):
        s = self.h.trigger()
        self.h.frame(1); self.h.frame(2)
        self.m.finish(s, "event_ended")
        self.run_sampler()
        self.assertEqual(self.row()[0]["person"], "Alice")
        payload = next(c.args[1] for c in self.p.client.publish.call_args_list if c.args[0] == "faceid/v1/recognitions")
        self.assertIn('"live": true', payload)
        self.finalize(s)
        event, statuses = self.row()
        self.assertEqual((event["status"], event["person"]), ("recognized", "Alice"))
        self.assertEqual(statuses.count("door_request_not_sent"), 1)
        self.assertNotIn("access1", self.order)

    def test_the_end_of_event_worker_saves_a_held_recognition_itself(self):
        s = self.h.trigger()
        self.h.frame(1); self.h.frame(2)
        self.m.finish(s, "event_ended")
        self.finalize(s)
        self.assertEqual(self.row()[0]["person"], "Alice")
        self.assertIn("faceid/v1/recognitions", self.topics())
        self.assertNotIn("event-1", self.p.events)

    def test_a_stream_reset_does_not_lose_the_recognition(self):
        s = self.h.trigger()
        self.h.frame(1); self.h.frame(2)
        self.h.reader.generation = 2
        s["st"]["records_due"] = time.monotonic()
        self.run_sampler()
        self.assertIn("faceid/v1/recognitions", self.topics())
        self.assertEqual(self.row()[0]["status"], "recognized")

    def test_a_camera_access1_lists_on_no_door_is_saved_at_once(self):
        use_doors(self.integration)
        s = self.h.trigger()
        self.h.frame(1); self.h.frame(2)
        self.assertEqual(self.row()[0]["status"], "recognized")
        self.assertIsNone(s["st"].get("held_records"))
        self.m.finish(s, "event_ended"); self.finalize(s)
        self.assertNotIn("door_request_not_sent", self.row()[1])
        self.assertEqual(self.integration.status()["door_cameras"], [])

    def test_a_restarted_session_waits_for_the_held_recognition(self):
        s = self.h.trigger()
        self.h.frame(1); self.h.frame(2)
        self.m.finish(s, "transport_disconnected")
        old = self.p.events["event-1"]
        self.assertIsNotNone(old["held_records"])
        update = dict(kind="update", frame_time=time.time())
        self.assertIsNone(self.h.trigger("event-1", **update))
        self.assertIs(self.p.events["event-1"], old)
        old["records_due"] = time.monotonic()
        self.run_sampler()
        self.assertEqual(self.row()[0]["person"], "Alice")

    def test_a_request_that_could_not_be_queued_is_named(self):
        self.integration._queue = SimpleNamespace(put_nowait=Mock(side_effect=listener.queue.Full))
        self.h.trigger()
        for n in (1, 2, 3):
            self.h.frame(n)
        event, statuses = self.row()
        self.assertEqual(event["status"], "recognized")
        self.assertIn("door_request_failed", statuses)

    def test_saving_still_waits_for_the_post_to_start(self):
        gate = threading.Event()

        def asked(event):
            self.order.append("access1")
            threading.Timer(.15, lambda: (self.order.append("post"), gate.set())).start()
            return gate
        self.integration.enqueue = asked
        self.h.trigger()
        for n in (1, 2, 3):
            self.h.frame(n)
        self.assertEqual(self.order[:3], ["access1", "post", "picture"])


if __name__ == "__main__":
    unittest.main()
