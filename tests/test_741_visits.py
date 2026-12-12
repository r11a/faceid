"""6.12.2: one card per visit with a count; recognition messages after an instant Access1 block."""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from app.audit import AuditStore
from app.mqtt_listener import EventProcessor
from app.presence import RecognitionSessionTracker
from app.recognition_capture import LIFECYCLE, _safe_fields
import test_stream_observation as stream_tests


class VisitTrackerTests(unittest.TestCase):
    def test_repeats_join_the_visit_and_another_camera_starts_a_new_one(self):
        tracker = RecognitionSessionTracker(gap_seconds=300)
        walk = [("a1", "2", 1000), ("a2", "2", 1017), ("a3", "2", 1034),
                ("b1", "Enterance", 1060), ("a4", "2", 1080), ("a5", "2", 1090),
                ("a6", "2", 1400)]
        result = [tracker.classify_visit("Evron", camera, ts, eid) for eid, camera, ts in walk]
        self.assertEqual(result, [
            ("arrival", "a1"), ("presence_update", "a1"), ("presence_update", "a1"),
            ("camera_transition", "b1"), ("camera_transition", "a4"), ("presence_update", "a4"),
            ("arrival", "a6"),
        ])

    def test_continuous_sighting_is_its_own_visit_and_classify_is_unchanged(self):
        tracker = RecognitionSessionTracker(gap_seconds=300)
        tracker.classify_visit("Evron", "2", 1000, "a1")
        self.assertEqual(tracker.classify_visit("Evron", "2", 1010, "c1", new_visit=True), ("arrival", "c1"))
        self.assertEqual(tracker.classify_visit("Evron", "2", 1020, "a2"), ("presence_update", "c1"))
        plain = RecognitionSessionTracker(gap_seconds=300)
        self.assertEqual([plain.classify("A", "front", t) for t in (1000, 1100)], ["arrival", "presence_update"])


class VisitListTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.audit = AuditStore(Path(self.temp.name) / "audit.db")
        self.base = time.time() - 3600

    def add(self, eid, camera, offset, *, person="Evron", occurrence="arrival", visit=None, status="recognized"):
        self.audit.start_event(eid, camera, self.base + offset)
        self.audit.finalize(eid, status, end_ts=self.base + offset + 1, person=person, score=.7, margin=.5,
                            confirmations=3, occurrence=occurrence, visit_event_id=visit)

    def visit(self, eids, camera="2", start=0):
        for index, eid in enumerate(eids):
            self.add(eid, camera, start + index * 17, occurrence="arrival" if index == 0 else "presence_update",
                     visit=eids[0])

    def shown(self, **kwargs):
        result = self.audit.search_events(confirmed_identity=True, **kwargs)
        return [(row["event_id"], row["visit_count"]) for row in result["events"]], result["total"]

    def test_five_recognitions_are_one_card_showing_the_latest(self):
        self.visit(["p1", "p2", "p3", "p4", "p5"])
        rows, total = self.shown()
        self.assertEqual((rows, total), ([("p5", 5)], 1))
        row = self.audit.search_events()["events"][0]
        self.assertEqual(row["visit_event_id"], "p1")
        self.assertAlmostEqual(row["visit_first_ts"], self.base)
        self.assertEqual(len(self.audit.search_events(include_presence_updates=True)["events"]), 5)
        self.assertEqual([r["event_id"] for r in self.audit.recent()], ["p5"])

    def test_camera_moves_give_separate_cards(self):
        self.visit(["a1", "a2", "a3"], "2", 0)
        self.add("b1", "Enterance", 60, occurrence="camera_transition", visit="b1")
        self.visit(["c1", "c2"], "2", 80)
        rows, total = self.shown()
        self.assertEqual(rows, [("c2", 2), ("b1", 1), ("a3", 3)])
        self.assertEqual(total, 3)

    def test_old_repeats_without_a_visit_stay_hidden(self):
        self.add("old1", "2", 0)
        self.add("old2", "2", 17, occurrence="presence_update")
        self.assertEqual(self.shown(), ([("old1", 1)], 1))
        self.assertEqual(self.audit.person_statistics()["Evron"]["appearances"], 1)

    def test_corrected_repeat_leaves_its_visit(self):
        self.visit(["p1", "p2", "p3", "p4", "p5"])
        self.audit.set_ground_truth("p3", "Dana")
        self.audit.set_ground_truth("p5", "__unknown__")
        rows, _ = self.audit.search_events()["events"], None
        shown = {r["event_id"]: r["visit_count"] for r in rows}
        self.assertEqual(shown, {"p4": 3, "p3": 1, "p5": 1})

    def test_dates_pick_the_latest_member_inside_the_range(self):
        self.visit(["p1", "p2", "p3"])
        rows, total = self.shown(date_to=self.base + 20)
        self.assertEqual((rows, total), ([("p2", 3)], 1))

    def test_visit_survives_the_end_of_event_finalize(self):
        self.visit(["p1", "p2"])
        self.audit.finalize("p2", "recognized", person="Evron", occurrence="presence_update")
        self.assertEqual(self.shown()[0], [("p2", 2)])

    def test_migration_adds_column_and_index_without_changing_rows(self):
        from contextlib import closing
        path = Path(self.temp.name) / "old.db"
        now = time.time()
        with closing(sqlite3.connect(path)) as con, con:
            con.execute("""CREATE TABLE events (event_id TEXT PRIMARY KEY, camera TEXT NOT NULL,
                start_ts REAL, end_ts REAL, status TEXT NOT NULL DEFAULT 'processing', person TEXT,
                score REAL, margin REAL, confirmations INTEGER NOT NULL DEFAULT 0,
                created_ts REAL NOT NULL, updated_ts REAL NOT NULL)""")
            con.execute("INSERT INTO events VALUES ('e1','2',?,?,'recognized','Evron',.7,.5,3,?,?)", (now, now, now, now))
        AuditStore(path)
        with closing(sqlite3.connect(path)) as con:
            columns = {row[1] for row in con.execute("PRAGMA table_info(events)")}
            indexes = {row[1] for row in con.execute("PRAGMA index_list(events)")}
            row = con.execute("SELECT event_id,status,person,score,visit_event_id FROM events").fetchone()
        self.assertIn("visit_event_id", columns)
        self.assertIn("events_visit_idx", indexes)
        self.assertEqual(row, ("e1", "recognized", "Evron", .7, None))

    def test_dashboard_query_stays_fast_on_a_large_log(self):
        with self.audit._connection() as con:
            rows = []
            for visit in range(10000):
                for repeat in range(5):
                    eid = f"v{visit}-{repeat}"
                    rows.append((eid, f"cam{visit % 4}", self.base + visit * 10 + repeat, "recognized",
                                 f"P{visit % 50}", "presence_update" if repeat else "arrival", f"v{visit}-0"))
            con.executemany("INSERT INTO events(event_id,camera,start_ts,status,person,occurrence,"
                            "visit_event_id,created_ts,updated_ts) VALUES (?,?,?,?,?,?,?,0,0)", rows)
        started = time.perf_counter()
        result = self.audit.search_events(limit=60, confirmed_identity=True)
        elapsed = time.perf_counter() - started
        self.assertEqual(result["total"], 10000)
        self.assertEqual(result["events"][0]["visit_count"], 5)
        self.assertLess(elapsed, 2.0)


class StreamVisitAndMessageTests(unittest.TestCase):
    def setUp(self):
        self.h = stream_tests.StreamTests("test_bystander_can_be_present_without_receiving_event")
        self.h.setUp(); self.addCleanup(self.h.doCleanups)
        self.p = self.h.p
        self.p.audit = AuditStore(self.h.root / "events.db")

    def walk(self, eid, start, frames):
        s = self.h.trigger(eid, start_time=start)
        for n in frames:
            self.h.frame(n)
        return s

    def test_passes_17_seconds_apart_show_one_card_with_the_latest(self):
        base = time.time()
        for k, (eid, offset) in enumerate((("pass-1", 0), ("pass-2", 17), ("pass-3", 34), ("pass-4", 340))):
            self.h.integration.config["cameras"]["front"] = "camera-1"
            s = self.walk(eid, base + offset, (10 * k + 1, 10 * k + 2, 10 * k + 3))
            self.assertTrue(s["st"]["done"])
            self.h.integration.config["cameras"].pop("front")
            self.h.integration.present(self.h.integration._queue.get_nowait())
            self.p._audit_flush()
        rows = self.p.audit.search_events(confirmed_identity=True)["events"]
        self.assertEqual([(r["event_id"], r["visit_count"]) for r in rows], [("pass-4", 1), ("pass-3", 3)])

    def messages(self, known):
        self.p._publish_notification = EventProcessor._publish_notification.__get__(self.p)
        self.p._publish_recognition = EventProcessor._publish_recognition.__get__(self.p)
        self.p.dispatcher = None
        self.p.client = Mock(); self.p.client.publish.return_value = SimpleNamespace(rc=0)
        if not known:
            # Preserve our recognition-only behavior for initially unmapped cameras.
            # Here mapping disappears after proof collection, immediately before enqueue.
            enqueue = self.h.integration.enqueue
            def lose_mapping(event):
                self.h.integration.config["cameras"].pop("front", None)
                return enqueue(event)
            self.h.integration.enqueue = lose_mapping
        self.h.integration.start_worker()
        s = self.walk("pass-1", time.time(), (1, 2, 3))
        deadline = time.monotonic() + 3
        while self.h.m.sessions and time.monotonic() < deadline:
            time.sleep(.02)
        return s, {c.args[0]: c.args[1] for c in self.p.client.publish.call_args_list}

    def test_instant_access1_block_still_sends_the_recognition_messages(self):
        s, published = self.messages(known=False)
        self.assertIn("faceid/v1/recognitions", published)
        self.assertIn('"live": true', published["faceid/v1/recognitions"])
        self.assertIn("faceid/front/person", published)
        self.assertFalse(self.h.m.sessions)
        stages = [entry.get("stage") for entry in s["timeline"]]
        self.assertEqual(stages.count("qualifying_sample"), 3)
        self.assertEqual(s["timeline"][-1].get("reason"), "access1_blocked")

    def test_relay_answer_still_sends_the_recognition_messages(self):
        _, published = self.messages(known=True)
        self.assertIn("faceid/v1/recognitions", published)

    def test_answer_between_samples_ends_the_session_at_once(self):
        s = self.walk("pass-1", time.time(), (1,))
        # 7.1.0: an answer acts only on the session whose proof it carried.
        self.h.m.receipt({"event_id": "pass-1"}, {"state": "blocked"})
        self.assertTrue(self.h.m.sessions)
        self.h.m.receipt({"event_id": "pass-1", "stream_proof": s["st"]["stream_proof"]}, {"state": "blocked"})
        self.assertFalse(self.h.m.sessions)
        self.assertEqual(s["timeline"][-1].get("reason"), "access1_blocked")


class CaptureTests(unittest.TestCase):
    def test_visit_record_is_kept_and_sanitised(self):
        self.assertIn("recognition_visit", LIFECYCLE)
        self.assertEqual(_safe_fields({"occurrence": "presence_update", "new_visit": False}),
                         {"occurrence": "presence_update", "new_visit": False})
        self.assertEqual(_safe_fields({"occurrence": "Evron at the door", "new_visit": "yes"}), {})


if __name__ == "__main__":
    unittest.main()


class StreamSetupDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.h = stream_tests.StreamTests("test_bystander_can_be_present_without_receiving_event")
        self.h.setUp(); self.addCleanup(self.h.doCleanups)
        self.walk = Mock()
        self.h.p.setup_walk_test = self.walk

    def test_session_finish_uses_production_setup_walk_test_attribute(self):
        session = self.h.trigger()
        self.h.m.finish(session, "local_network_trust_required")
        self.walk.note_session.assert_called_once()
        self.assertEqual(self.walk.note_session.call_args.args[:3], ("event-1", "front", "local_network_trust_required"))

    def test_only_expired_window_followed_by_update_is_reported_as_long_event(self):
        session = self.h.trigger()
        self.h.m.finish(session, "observation_expired")
        self.h.trigger(kind="update")
        self.h.trigger(kind="update")
        self.walk.note_long_event.assert_called_once_with("event-1", "front")
        other = self.h.trigger("recognized-event")
        self.h.m.finish(other, "access1_accepted")
        self.h.trigger("recognized-event", kind="update")
        self.walk.note_long_event.assert_called_once()
