"""Independent person events, raw footage, identity isolation, and review retention."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient

from app.access1_admin import require_setup_admin
from app.audit import AuditStore
from app.webui import build_app
from tests.test_media_store import RecordingResponse
from tests.test_webui_clip import FakeGallery


class EntryReviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.audit = AuditStore(root / "audit.db")
        self.frigate = Mock(timeout=1)
        self.processor = SimpleNamespace(audit=self.audit, frigate=self.frigate,
            camera_profiles=SimpleNamespace(all=lambda: {"Door": {"enabled": True},
                                                         "Other": {"enabled": True},
                                                         "Off": {"enabled": False}}))
        self.app = build_app({"faceid": {}}, SimpleNamespace(), FakeGallery(), self.processor,
                             root, Path(__file__).parents[1] / "static")
        self.app.dependency_overrides[require_setup_admin] = lambda: "admin"
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.row = dict(camera="Door", label="person", id="123.2-ab", start_time=125., end_time=148.,
                        has_clip=True)
        self.data = [self.row]
        self.url = "/api/entry-review"
        self.params = dict(camera="Door", after=120, before=180)
        self.frigate.request.side_effect = self.upstream

    def upstream(self, method, path, **kwargs):
        self.assertEqual(method, "GET")
        if path.endswith("clip.mp4"):
            return RecordingResponse()
        r = RecordingResponse()
        r.json = lambda: self.data
        return r

    def read(self, **params):
        r = self.client.get(self.url, params={**self.params, **params})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("no-store", r.headers["cache-control"])
        return r.json()

    def add(self, eid, camera, start, status="recognized", ts=None):
        self.audit.start_event(eid, camera, start)
        if ts:
            self.audit.observation(eid, 1, status, ts=ts)
        self.audit.finalize(eid, status, person="Alex" if status == "recognized" else "Unconfirmed",
                            end_ts=170.)

    def test_no_detection_is_a_candidate_never_an_automatic_miss(self):
        self.data.extend([dict(self.row, camera="Other"), dict(self.row, label="cat"),
                          dict(self.row, end_time=None), dict(self.row, id="../index")])
        result = self.read()
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual((result["summary"]["unmatched"],result["summary"]["missed"]), (1,0))
        self.assertEqual(self.frigate.request.call_count, 1)
        key = result["events"][0]["id"]
        target = f"{self.url}/{key}?camera=Door"
        for value in ["wrong", "correct", "not_a_label"]:
            self.assertEqual(self.client.post(target,json={"label":value}).status_code,422)
        self.assertEqual(self.client.post(target,json={"label":"missed"}).status_code,200)
        self.processor.audit = AuditStore(self.audit.path, retention_days=0)
        self.assertEqual(self.read()["summary"]["missed"],1)
        self.assertEqual(self.audit.recent(), [])
        self.audit.prune(1)
        self.assertEqual(self.read()["summary"]["reviewed"], 0)

    def test_late_confirmation_same_camera_no_candidate_name_and_multiple_people(self):
        self.add("native-late", "Door", 20, ts=135)
        self.add("native-neighbor", "Other", 130, ts=135)
        self.add("native-uncertain", "Door", 130, "ambiguous")
        self.add("native-after", "Door", 128, ts=148)
        row = self.read()["events"][0]
        self.assertEqual([(r["event_id"],r["person"],r["ts"]) for r in row["matches"]],
                         [("native-late","Alex",135),("native-uncertain",None,130)])
        target = f"{self.url}/{row['id']}?camera=Door"
        payload = dict(label="correct",extra_labels=["missed","unknown","wrong"])
        self.assertEqual(self.client.post(target,json=payload).status_code,200)
        self.assertEqual(self.read()["summary"],dict(reviewed=1,entries=4,correct=1,missed=1,unknown=1,wrong=1,unmatched=0))
        self.assertIsNone(self.audit.event_detail("native-late")["event"]["ground_truth"])
        self.assertEqual(self.client.post(target,json=dict(label="exit", extra_labels=["correct"])).status_code,422)
        self.client.post(target,json={"label":"clear"})
        self.assertEqual(self.read()["summary"]["entries"],0)
        self.assertEqual(self.client.get(f"{self.url}/{row['id']}/clip?camera=Door").status_code,200)
        self.assertEqual(self.frigate.request.call_args.args[1],"/api/events/123.2-ab/clip.mp4")

    def test_recording_windows_count_only_retained_time_and_keep_partial_edges(self):
        self.data = [dict(start_time=120, end_time=135), dict(start_time=130, end_time=139),
                     dict(start_time=181, end_time=202)]
        self.add("native-gap", "Door", 141)
        self.add("native-edge", "Door", 182)
        result = self.read(after=126,before=186,recordings=True)
        self.assertEqual(self.frigate.request.call_args.args[1], "/api/Door/recordings")
        latest, earliest = result["events"]
        self.assertEqual((latest["coverage_seconds"],earliest["coverage_seconds"]), (5,13))
        self.assertEqual(earliest["matches"], [])
        self.assertEqual(latest["matches"][0]["person"], "Alex")
        target = f"{self.url}/{earliest['id']}/clip"
        self.assertEqual(self.client.get(target+"?camera=Other").status_code,409)
        r=self.client.get(target+"?camera=Door", headers={"Range":"bytes=0-100"})
        self.assertEqual(r.content,RecordingResponse.content)
        self.assertEqual(self.frigate.request.call_args.args[1],"/api/Door/start/126.000/end/150.000/clip.mp4")
        self.assertEqual(self.frigate.request.call_args.kwargs["headers"]["Range"],"bytes=0-100")

    def test_all_routes_require_admin_and_real_server_metadata(self):
        for params in [dict(camera="Off"),dict(camera="Bad"),dict(after="nan"),dict(before=999999),
                       dict(recordings=True,before=2000)]:
            self.assertIn(self.client.get(self.url, params={**self.params,**params}).status_code,(400,404,422))
        self.assertEqual(self.client.get(self.url+"/fake/clip?camera=Door").status_code,409)
        self.app.dependency_overrides.clear()
        self.assertEqual(self.client.get(self.url,params=self.params).status_code,403)
        self.assertEqual(self.client.get(self.url+"/event-aa/clip?camera=Door").status_code,403)
        self.assertEqual(self.client.post(self.url+"/event-aa?camera=Door",json={"label":"missed"}).status_code,403)
        self.frigate.request.assert_not_called()

    def test_invalid_upstream_is_not_empty_success(self):
        self.data={"error":"no recording"}
        self.assertEqual(self.client.get(self.url, params=self.params).status_code, 502)
