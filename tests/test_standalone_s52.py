"""Offline integration of native per-person evidence with Standalone's paired Camera Path."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from queue import Full, Queue
import tempfile
from types import SimpleNamespace
import time
import unittest
from unittest.mock import Mock, patch

import numpy as np
from fastapi.testclient import TestClient

from door_pool import use_doors
from app import edition, event_sources
from app.access1 import Access1Integration
from app.audit import AuditStore
from app.camera_profiles import CameraProfiles, valid_alias
from app.gallery import Gallery
from app.webui import build_app
from app.setup_wizard import WalkTest
from test_6100 import ONE, SHAPE, watcher
import test_stream_observation as stream_tests


class StandalonePath(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"FACEID_EDITION": "standalone", "FACEID_RECORDER": "external"})
        env.start()
        self.addCleanup(env.stop)
        self.f = f = stream_tests.StreamTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.gallery = f.p.gallery = Gallery(f.root / "site")
        image = np.zeros((64, 64, 3), np.uint8)
        for index, name in enumerate(("Alice", "Bob")):
            slug = self.gallery.create_person(name)
            self.gallery.add_face(slug, image, self.vector(index, 0))
        f.p.audit = AuditStore(f.root / "recognitions.db")
        f.p.camera_profiles = f.profiles = CameraProfiles(f.root / "direct.json")
        f.profiles.add_direct_camera("front", "rtsp://192.168.1.2/front")
        f.m.native.reader = Mock(return_value=f.reader)
        f.m.online = False
        f.frigate.base = ""
        self.peer = f.p.access1 = Access1Integration(
            f.root, f.p.audit, gallery=self.gallery, processor=f.p,
            options={"enabled": True, "paired": True, "directory_token": "x" * 40})
        self.peer.transport = Mock()
        directory = self.peer.directory()
        self.people = {p["name"]: p["id"] for p in directory["people"]}
        self.camera = directory["cameras"][0]["id"]
        use_doors(self.peer, self.camera)
        self.client = TestClient(self.peer.directory_app())
        self.started = datetime.now(timezone.utc)
        self.monotonic = time.monotonic()
        self.elapsed = 0.0
        for clock, read in (("time.time", lambda: self.started.timestamp() + self.elapsed),
                            ("time.monotonic", lambda: self.monotonic + self.elapsed)):
            fixed = patch(clock, side_effect=read)
            fixed.start()
            self.addCleanup(fixed.stop)
        self.sights = {}

    @staticmethod
    def vector(index, sequence):
        # Independent gallery identities with a different valid observation per camera frame.
        vector = np.zeros(512, np.float32)
        vector[index] = 1
        vector[3] = sequence / 1000
        return vector / np.linalg.norm(vector)

    def begin(self, eid, box):
        sight = event_sources.sighting(
            source="native", event_id=eid, camera="front", kind="new", start_time=time.time(),
            ended=False, box={"box": box, "frame_time": time.time(), "space": "stream"})
        self.sights[eid] = sight
        self.f.m.sighting(sight)
        return self.f.m.sessions[eid]["st"]

    def frames(self, numbers, identities):
        for n in numbers:
            self.elapsed = n / 4
            for sight in self.sights.values():
                self.f.m.sighting({**sight, "kind": "update", "box": {**sight["box"], "frame_time": time.time()}})
            faces = []
            for index, box in identities:
                face = self.f.face(n, bbox=box)
                face.normed_embedding = self.vector(index, n)
                faces.append(face)
            self.f.frame(n, faces)

    def end(self, eid):
        sight = self.sights.pop(eid)
        self.f.m.sighting({**sight, "kind": "end", "ended": True})

    def results(self, person):
        response = self.client.post("/access1/v1/sightings", headers={"Authorization": "Bearer " + "x"*40},
            json={"person_id": self.people[person], "camera_ids": [self.camera],
                  "binding_start_by_camera": {self.camera: self.started.isoformat()},
                  "start_utc": (self.started - timedelta(seconds=1)).isoformat(),
                  "end_utc": (self.started + timedelta(minutes=1)).isoformat()})
        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["items"]
        self.assertTrue(all(row["person_id"] == self.people[person] and row["camera_id"] == self.camera
                            for row in rows))
        return [row["event_id"] for row in rows]

    def two_people(self, right_identity=1):
        left = self.begin("native-left", [0, 0, 49, 100])
        right = self.begin("native-right", [51, 0, 100, 100])
        self.frames((1, 2, 3, 4), [(0, [2, 30, 42, 70]), (right_identity, [58, 30, 98, 70])])
        return left, right

    def test_two_real_gallery_matches_have_separate_liveness_requests_and_history(self):
        left, right = self.two_people()
        self.assertEqual((left["best_person"], right["best_person"]), ("Alice", "Bob"))
        self.assertEqual((left["liveness_subject"], right["liveness_subject"]), ("alice", "bob"))
        self.assertTrue(left["liveness"]["confirmed"] and right["liveness"]["confirmed"])
        self.assertNotEqual(self.people["Alice"], self.people["Bob"])
        self.assertEqual(self.results("Alice"), ["native-left"])
        self.assertEqual(self.results("Bob"), ["native-right"])
        requests = [self.peer._queue.get_nowait() for _ in range(2)]
        self.assertEqual({(e["event_id"], e["person_id"]) for e in requests},
                         {("native-left", self.people["Alice"]), ("native-right", self.people["Bob"])})
        self.assertTrue(self.peer._queue.empty())
        self.peer.transport.call.assert_not_called()

    def test_walk_test_on_native_camera_keeps_both_people_out_of_search_and_queue(self):
        walk = self.f.p.setup_walk_test = WalkTest()
        test = walk.start("front")
        left, right = self.two_people()
        self.assertTrue(left["sighting_walk_test"] and right["sighting_walk_test"])
        walk.stop("front", test["started_at"])
        self.assertEqual(self.results("Alice"), [])
        self.assertEqual(self.results("Bob"), [])
        self.assertTrue(self.peer._queue.empty())
        self.peer.transport.call.assert_not_called()

    def test_bystander_without_liveness_cannot_share_recognition(self):
        self.f.p.liveness.analyze.side_effect = lambda image, face: (
            {"state": "live", "live": True, "score": .95, "face_px": 40} if face.bbox[0] < 50 else
            {"state": "spoof", "live": False, "score": .01, "face_px": 40})
        self.two_people()
        self.assertEqual(self.results("Alice"), ["native-left"])
        self.assertEqual(self.results("Bob"), [])
        self.assertEqual(self.peer._queue.get_nowait()["person_id"], self.people["Alice"])
        self.assertTrue(self.peer._queue.empty())

    def test_unknown_bystander_has_no_sighting_or_request(self):
        self.two_people(right_identity=2)
        self.assertEqual(self.results("Alice"), ["native-left"])
        self.assertEqual(self.results("Bob"), [])
        self.assertEqual(self.peer._queue.get_nowait()["person_id"], self.people["Alice"])
        self.assertTrue(self.peer._queue.empty())

    def test_repeated_match_preserves_audit_identity_without_a_second_arrival_or_request(self):
        for sequence, eid in ((1, "first"), (4, "second")):
            self.begin(eid, [0, 0, 100, 100])
            self.frames(range(sequence, sequence + 3), [(0, [2, 30, 42, 70])])
            self.end(eid)
        with self.f.p.audit._connection() as connection:
            rows = connection.execute(
                "SELECT event_id, status, occurrence, sighting_person_id FROM events ORDER BY event_id").fetchall()
        self.assertEqual(rows, [("first", "recognized", "arrival", self.people["Alice"]),
                                ("second", "recognized", "presence_update", self.people["Alice"])])
        self.assertEqual(self.results("Alice"), ["first"])
        self.assertEqual(self.peer._queue.get_nowait()["event_id"], "first")
        self.assertTrue(self.peer._queue.empty())

    def test_second_event_can_queue_after_definite_first_rejection(self):
        # A request that was never queued must not hold this person's door claim.
        with patch.object(self.peer._queue, "put_nowait", side_effect=Full):
            self.begin("unqueued", [0, 0, 100, 100])
            self.frames((1, 2, 3), [(0, [2, 30, 42, 70])])
        self.end("unqueued")
        self.assertTrue(self.peer._queue.empty())
        self.begin("reconnected", [0, 0, 100, 100])
        self.frames((4, 5, 6), [(0, [2, 30, 42, 70])])
        self.assertEqual(self.peer._queue.qsize(), 1)


class NativeCompatibility(unittest.TestCase):
    def test_stream_loss_interrupts_the_two_seconds_of_observed_empty_doorway(self):
        w, source = watcher()
        for t in (0, .25):
            w.frame(ONE, SHAPE, t, t)
        w.frame([], SHAPE, 1.0, 1.0)
        w.no_frame(8.0)
        self.assertEqual(source.released, [])
        w.frame([], SHAPE, 8.5, 8.5)
        self.assertEqual(source.released, [])

    def test_same_time_observations_on_distinct_valid_camera_names_have_distinct_ids(self):
        names = ["entry_" + "a" * 76 + suffix for suffix in ("_east", "_west")]
        ids = []
        for name in names:
            self.assertTrue(valid_alias(name))
            w, source = watcher()
            w.camera = name
            for t in (0, .25):
                w.frame(ONE, SHAPE, t, t)
            ids.append(source.sent[0]["id"])
        self.assertNotEqual(*ids)

    def test_health_edition_versions(self):
        # Exercise the normal HTTP route in both server modes.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            processor = SimpleNamespace(frigate=SimpleNamespace(secure_mode=True, username="", verify_tls=True),
                                        events={}, queue=Queue(), audit=None)
            app = build_app({"faceid": {}}, SimpleNamespace(), SimpleNamespace(persons=lambda: {}),
                            processor, path, path)
            client = TestClient(app)
            for setting, expected in (("standalone", "7.10.3-s6.0"), ("", "7.10.3")):
                with self.subTest(edition=setting), patch.dict(os.environ, {"FACEID_EDITION": setting}):
                    self.assertEqual(edition.build(), expected)
                    response = client.get("/api/health")
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["version"], expected)
