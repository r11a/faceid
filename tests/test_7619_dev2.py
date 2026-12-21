"""The second developer's acceptance cases from the review of 7.6.17 (2026-12-20), unchanged, with their helpers."""
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
import gc
import json
import sqlite3
import sys
import tempfile
import time
import unittest
import numpy as np

sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "tests")]
from fastapi.testclient import TestClient
from app.access_control import AccessControl
from app.audit import AuditStore
from app.backup_util import build_backup_gz, write_backup_file
from app.main import restore_audit
from app.webui import build_app
from app.calibration import _predict
from app.camera_profiles import CameraProfiles
from app.decision import DecisionAccumulator, DecisionPolicy
from app.gallery import Gallery
from app.setup_wizard import PROFILES_FILE, SITE_FORMAT, SITE_VERSION, import_site


def client(root, role=None):
    g = Gallery(root)
    service = None
    if role:
        service = Mock()
        service.session.return_value = {"enforced": True, "role": role}
        service.allowed.side_effect = AccessControl.allowed
    p = Mock(camera_profiles=None, access_control=service)
    with patch("app.webui.register_access1_routes"):
        app = build_app({"faceid": {}}, Mock(), g, p, root, Path.cwd() / "static")
    return TestClient(app, raise_server_exceptions=False), g


def seed(root, label):
    db = AuditStore(root / "audit.db")
    db.start_event(label, "cam", time.time())
    del db
    gc.collect()


def ids(root):
    with closing(sqlite3.connect(root / "audit.db")) as con:
        return sorted(row[0] for row in con.execute("SELECT event_id FROM events"))


class Contracts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(gc.collect)
        self.root = Path(tmp.name)

    def test_merge_survives_two_starts(self):
        live, other = self.root / "site", self.root / "source"
        seed(live, "current")
        seed(other, "archive")
        Gallery(other).create_person("Archive")
        api, _ = client(live)
        response = api.post("/api/restore?merge=true",
                            files={"file": ("merge.tar.gz", build_backup_gz(other))})
        self.assertEqual(response.status_code, 200)
        for _ in range(2):
            gc.collect()
            restore_audit(live)
        self.assertIn("current", ids(live))

    def test_backup_names_do_not_collide(self):
        folder = self.root / "backups"
        with patch("app.backup_util.time.strftime", return_value="20010101-010101"):
            original = write_backup_file(self.root, folder)
            Gallery(self.root).create_person("Extra")
            second = write_backup_file(self.root, folder)
            self.assertNotEqual(original, second)

    def test_health_viewer(self):
        self.check_health("viewer")

    def test_health_operator(self):
        self.check_health("operator")

    def check_health(self, role):
        api, _ = client(self.root, role)
        result = api.get("/api/health")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(set(result.json()), {"status", "version", "queue"})
        self.assertIn("no-store", result.headers.get("cache-control", ""))

    def test_calibration_agrees_with_first_confirmation(self):
        items = [("Bob", .46), ("Bob", .46), ("Alice", .49), ("Alice", .49)]
        rows = [dict(status="ambiguous", person=p, score=s, margin=.23, runner_up_score=s-.23) for p, s in items]
        engine = DecisionAccumulator(DecisionPolicy(match_threshold=.44, match_margin=.20))
        choice = None
        for i, (person, score) in enumerate(items):
            vote = engine.add(key=str(i), person=person, slug=person.lower(), score=score,
                              runner_up="other", runner_up_score=score-.23, ignore_group=None, ignore_score=0.)
            if vote.status == "recognized":
                choice = vote.person
                break
        self.assertIsNotNone(choice)
        self.assertEqual(_predict(rows, .44, .20, 2), choice)

    def test_calibration_excludes_duplicate(self):
        a = dict(status="ambiguous", person="One", score=.8, margin=.3)
        self.assertIsNone(_predict([a, dict(a, status="duplicate")], .5, .08, 2))

    def test_no_reference_without_file(self):
        g = Gallery(self.root)
        slug = g.create_person("Example")
        with patch("app.gallery.cv2.imwrite", return_value=False):
            try:
                file = g.add_face(slug, np.zeros((48, 48, 3), np.uint8), np.eye(1, 512, dtype=np.float32)[0])
            except (OSError, ValueError, RuntimeError):
                file = None
        if file:
            self.assertTrue((g.persons_dir / slug / file).is_file())
        else:
            self.assertEqual(len(g._cache[slug]["emb"]), 0)

    def test_distinct_samples_in_same_millisecond(self):
        g = Gallery(self.root)
        image = np.zeros((48, 48, 3), np.uint8)
        vectors = np.eye(2, 512, dtype=np.float32)
        with patch("app.gallery.time.time", return_value=time.time()):
            a = g.save_unknown(image, vectors[0], {"camera": "first"})
            b = g.save_unknown(image + 50, vectors[1], {"camera": "second"})
        self.assertTrue(a and b)
        self.assertNotEqual(a, b, "two distinct crops received one ID")
        self.assertEqual(len(list(g.unknown_dir.glob("*.json"))), 2)

    def test_unreadable_profile_file_preserved(self):
        path = self.root / PROFILES_FILE
        bad = b'{"other":{"role":"entry"},'
        path.write_bytes(bad)
        try:
            CameraProfiles(path).update("front", min_face_px=48, role="observation")
        except (OSError, ValueError, RuntimeError):
            pass
        self.assertEqual(path.read_bytes(), bad, "normal save replaced damaged configuration")

    def test_partial_import_keeps_decode(self):
        path = self.root / PROFILES_FILE
        settings = dict(gpu_decode=True, decode_width=1280, decode_step=2)
        path.write_text(json.dumps({"front": settings}), encoding="utf-8")
        profiles = CameraProfiles(path)
        site = dict(format=SITE_FORMAT, version=SITE_VERSION, cameras={"front": {"min_face_px": 64}})
        import_site({"faceid": {}}, self.root, profiles, site, ["front"], apply=True)
        self.assertEqual(profiles.get("front")["min_face_px"], 64)
        self.assertEqual(profiles.get("front")["decode"], settings)

    def test_import_preview_leaves_file_unchanged(self):
        path = self.root / PROFILES_FILE
        path.write_text('{"front": {"min_face_px": 48}}', encoding="utf-8")
        before = path.read_bytes()
        site = dict(format=SITE_FORMAT, version=SITE_VERSION, cameras={"front": {"min_face_px": 64}})
        import_site({"faceid": {}}, self.root, CameraProfiles(path), site, ["front"], apply=False)
        self.assertEqual(before, path.read_bytes())


if __name__ == "__main__":
    unittest.main(verbosity=2)
