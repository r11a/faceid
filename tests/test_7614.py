"""7.6.14: no useful reference photo is lost, and every door camera's photos are counted."""
import json
import os
import queue
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

from app import gallery as gallery_module
from app.gallery import CLEAN_UP_SIMILARITY, KEEP_PER_CAMERA, Gallery
from app.gallery_coach import add_door_coverage, gallery_coach_report, review_references


def unit(v):
    return v / np.linalg.norm(v)


class Faces:
    """One person as several cameras see them: photos of one camera are about 0.74 alike."""

    def __init__(self, seed=1):
        self.rng = np.random.default_rng(seed)
        self.me = unit(self.rng.normal(size=512))
        self.looks = {}

    def near(self, center, cosine):
        r = self.rng.normal(size=512)
        r -= r @ center * center
        return (cosine * center + np.sqrt(1 - cosine ** 2) * unit(r)).astype(np.float32)

    def photo(self, camera, cosine=.86):
        look = self.looks.setdefault(camera, self.near(self.me, .72))
        return self.near(unit(look), cosine)

    def image(self):
        return self.rng.integers(0, 255, (96, 96, 3), np.uint8)


class GalleryCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.faces = Faces()
        self.gallery = Gallery(self.root)
        self.slug = self.gallery.create_person("Dana")
        self.camera_of = {}

    def add(self, camera, count=1, cosine=.86):
        names = []
        for _ in range(count):
            name = self.gallery.add_face(self.slug, self.faces.image(), self.faces.photo(camera, cosine),
                                         source={"camera": camera} if camera else None)
            self.camera_of[name] = camera
            names.append(name)
        return names

    @property
    def entry(self):
        return self.gallery._cache[self.slug]

    def in_use(self, camera):
        return sum(self.camera_of[name] == camera for name in self.entry["files"])

    @property
    def folder(self):
        return self.root / "persons" / self.slug

    def everything(self):
        """Every photo that still can be used or restored: name -> its vector."""
        kept = dict(zip(self.entry["files"], self.entry["emb"]))
        for name in kept:
            self.assertTrue((self.folder / name).is_file(), name)
        for row in self.gallery.trimmed(self.slug):
            saved = next(e for e in self.gallery._aside_log(self.slug) if e["file"] == row["file"])
            self.assertTrue((self.folder / "_trimmed" / row["file"]).is_file())
            kept[row["file"]] = np.array(saved["embedding"], np.float32)
        return kept

    def assert_nothing_lost(self):
        self.assertEqual(set(self.everything()), set(self.camera_of))


class NothingIsLostTests(GalleryCase):
    def test_a_full_gallery_takes_new_photos_and_deletes_none(self):
        self.add("yard", 40)
        self.add("door", 15)
        self.assertEqual(len(self.entry["files"]), 40)
        self.assertEqual(len(self.gallery.trimmed(self.slug)), 15)
        self.assert_nothing_lost()

    def test_lowering_the_limit_deletes_none(self):
        self.add("yard", 20)
        self.add("door", 10)
        self.gallery.max_per_person = 5
        self.assertEqual(self.gallery.enforce_cap_all(), 24)
        self.assertEqual((self.in_use("yard"), self.in_use("door")), (3, 3))   # above the limit, never below three
        self.assert_nothing_lost()

    def test_the_clean_up_deletes_none_and_keeps_three_per_camera(self):
        for camera in ("yard", "door"):
            self.add(camera, 12)
        same, alike = self.gallery.clean_up(.65)
        self.assertEqual((same, alike), (0, 18))
        self.assertEqual((self.in_use("yard"), self.in_use("door")), (3, 3))
        self.assert_nothing_lost()

    def test_setting_aside_by_hand_deletes_none(self):
        names = self.add("door", 14)
        for name in names[:12]:
            self.assertTrue(self.gallery.set_aside_face(self.slug, name, "blurred"))
        self.assertEqual(self.in_use("door"), 2)       # a person may go below three
        self.assert_nothing_lost()

    def test_photos_without_a_camera_are_kept_the_same_way(self):
        self.add(None, 8)
        self.gallery.clean_up(.5)
        self.assertEqual(len(self.entry["files"]), 3)
        self.assert_nothing_lost()

    def test_many_cameras_may_go_over_the_limit(self):
        self.gallery.max_per_person = 5
        for camera in "abcd":
            self.add(camera, 3)
        self.assertEqual(len(self.entry["files"]), 12)
        self.add("a")
        self.assertEqual(self.in_use("a"), 3)
        self.assertEqual(len(self.gallery.trimmed(self.slug)), 1)

    def test_a_new_photo_is_never_the_one_that_goes(self):
        self.gallery.max_per_person = 5
        self.add("door", 5)
        for _ in range(6):
            [name] = self.add("door")
            self.assertIn(name, self.entry["files"])
        self.assert_nothing_lost()

    def test_every_photo_comes_back_as_it_was(self):
        self.add("door", 9)
        before = dict(zip(self.entry["files"], self.entry["emb"].copy()))
        sources = dict(self.entry["sources"])
        pictures = {name: (self.folder / name).read_bytes() for name in before}
        self.gallery.clean_up(.6)
        for row in self.gallery.trimmed(self.slug):
            self.assertTrue(self.gallery.restore_trimmed(self.slug, row["file"]))
        self.gallery = Gallery(self.root)
        after = dict(zip(self.entry["files"], self.entry["emb"]))
        self.assertEqual(set(after), set(before))
        for name, vector in before.items():
            np.testing.assert_allclose(after[name], vector, atol=1e-5)
            self.assertEqual((self.folder / name).read_bytes(), pictures[name])
        self.assertEqual(self.entry["sources"], sources)
        self.assertFalse(list((self.folder / "_trimmed").glob("*.jpg")))

    def test_a_person_can_still_delete(self):
        names = self.add("door", 5)
        self.gallery.set_aside_face(self.slug, names[0], "")
        self.gallery.delete_trimmed(self.slug, names[0])
        self.assertEqual(self.gallery.trimmed(self.slug), [])
        self.gallery.delete_face(self.slug, names[1])
        self.assertFalse((self.folder / names[1]).exists())


class CleanUpTests(GalleryCase):
    def test_the_default_keeps_normal_photos_of_one_camera(self):
        self.add("yard", 6)
        self.add("door", 3)
        probes = [self.faces.photo("door") for _ in range(50)]
        score = lambda: np.median([self.gallery.match(p)[2] for p in probes])
        before = score()
        self.assertEqual(self.gallery.clean_up(), (0, 0))
        self.assertEqual(CLEAN_UP_SIMILARITY, .90)
        self.gallery.clean_up(.65)                     # and the old value no longer hurts this camera
        self.assertGreater(score(), before - .02)

    def test_the_preview_says_what_will_happen(self):
        for camera in ("yard", "door", None):
            self.add(camera, 7, cosine=.95)
        for name in self.entry["files"][:2]:          # two exact copies
            copy = self.gallery.add_face(self.slug, self.faces.image(), self.faces.photo("odd"), source={"camera": "door"})
            (self.folder / copy).write_bytes((self.folder / name).read_bytes())
            self.camera_of[copy] = "door"
        for threshold in (.6, .85, .95):
            with self.subTest(threshold=threshold):
                files = list(self.entry["files"])
                preview = self.gallery.clean_up(threshold, dry_run=True)
                self.assertEqual(self.entry["files"], files)
                self.assertEqual(self.gallery.clean_up(threshold), preview)
                self.assertEqual(len(files) - len(self.entry["files"]), sum(preview))
                self.assertEqual(self.gallery.clean_up(threshold), (0, 0))
        self.assert_nothing_lost()

    def test_only_the_same_file_counts_as_a_copy(self):
        flat = np.full((96, 96, 3), 120, np.uint8)
        for shade in (0, 1, 2, 3):                    # look alike to a picture hash, are four photos
            name = self.gallery.add_face(self.slug, flat + np.uint8(shade * 9), self.faces.photo(f"c{shade}", .5))
            self.camera_of[name] = None
        self.assertEqual(self.gallery.clean_up(.95), (0, 0))

    def test_of_two_copies_the_one_with_a_camera_stays(self):
        image, vector = self.faces.image(), self.faces.photo("door")
        bare = self.gallery.add_face(self.slug, image, vector)
        known = self.gallery.add_face(self.slug, image, self.faces.photo("yard"), source={"camera": "door"})
        self.assertEqual(self.gallery.clean_up(), (1, 0))
        self.assertEqual(self.entry["files"], [known])
        self.assertEqual(self.gallery.trimmed(self.slug)[0]["file"], bare)
        self.assertEqual(self.gallery.trimmed(self.slug)[0]["kind"], "same_image")


class InterruptedTests(GalleryCase):
    """A full disk or a power cut while photos are set aside."""

    def drop(self):
        return self.gallery.set_aside_face(self.slug, self.names[1], "blurred")

    def setUp(self):
        super().setUp()
        self.names = self.add("door", 5) + self.add("yard", 2)
        self.before = dict(zip(self.entry["files"], self.entry["emb"].copy()))

    def check(self, *, reopened=False):
        if reopened:
            self.gallery = Gallery(self.root)
        for name, vector in zip(self.entry["files"], self.entry["emb"]):
            np.testing.assert_array_equal(vector, self.before[name])      # each name with its own vector
        self.assertFalse({row["file"] for row in self.gallery.trimmed(self.slug)} & set(self.entry["files"]))
        self.assert_nothing_lost()

    def test_a_failed_write_changes_nothing(self):
        for name in ("_atomic_write_json", "_atomic_save_npy"):
            for fail_at in (1, 2):
                real, calls = getattr(gallery_module, name), []

                def write(*a, **k):
                    calls.append(1)
                    if len(calls) == fail_at:
                        raise OSError(28, "No space left on device")
                    return real(*a, **k)
                with self.subTest(write=name, fail_at=fail_at), patch.object(gallery_module, name, write):
                    if name == "_atomic_save_npy" and fail_at == 2:
                        continue
                    with self.assertRaises(OSError):
                        self.drop()
                self.assertEqual(self.entry["files"], self.names)
                self.assertEqual(self.gallery.trimmed(self.slug), [])
                self.check()
                self.check(reopened=True)

    def test_a_power_cut_at_any_point(self):
        """Every later write and removal is lost, also the ones that would clean up."""
        class PowerCut(BaseException):
            pass
        steps = 0
        for cut in range(1, 12):
            count, real = [0], {}

            def step(name):
                def call(*a, **k):
                    count[0] += 1
                    if count[0] >= cut:
                        raise PowerCut
                    return real[name](*a, **k)
                return call
            with tempfile.TemporaryDirectory() as temp:
                self.root = Path(temp)
                self.gallery, self.camera_of = Gallery(self.root), {}
                self.slug = self.gallery.create_person("Dana")
                self.names = self.add("door", 5) + self.add("yard", 2)
                self.before = dict(zip(self.entry["files"], self.entry["emb"].copy()))
                real.update(link=os.link, replace=os.replace, unlink=Path.unlink,
                            copyfile=gallery_module.shutil.copyfile)
                with patch.object(os, "link", step("link")), patch.object(os, "replace", step("replace")), \
                        patch.object(Path, "unlink", step("unlink")), patch.object(gallery_module.shutil, "copyfile", step("copyfile")):
                    try:
                        self.drop()
                        done = True
                    except PowerCut:
                        done = False
                with self.subTest(cut=cut):
                    self.check(reopened=True)
                    self.assertTrue(self.gallery.set_aside_face(self.slug, self.names[2], ""))     # it goes on working
                    self.check(reopened=True)
                if done:
                    break
                steps += 1
        self.assertTrue(done)
        self.assertGreaterEqual(steps, 4)

    def test_a_disk_error_leaves_new_photos_in_use(self):
        self.gallery.max_per_person = 7
        with patch.object(self.gallery, "_set_aside", side_effect=OSError("full")), self.assertLogs("app.gallery", "ERROR"):
            [name] = self.add("door")
        self.assertIn(name, self.entry["files"])
        self.assertEqual(len(self.entry["files"]), 8)
        with patch.object(self.gallery, "_set_aside", side_effect=OSError("full")), self.assertLogs("app.gallery", "ERROR"):
            self.assertEqual(self.gallery.enforce_cap_all(), 0)
        self.assertEqual(self.gallery.enforce_cap_all(), 1)

    def test_an_interrupted_restore_keeps_the_photo(self):
        real = gallery_module._atomic_write_json
        for target in ("meta.json", "log.json"):
            self.drop()     # 7.6.19: the first one is back in use under its own name
            def write(path, *a, **k):
                if path.name == target:
                    raise OSError("full")
                return real(path, *a, **k)
            with self.subTest(target=target), patch.object(gallery_module, "_atomic_write_json", write), self.assertRaises(OSError):
                self.gallery.restore_trimmed(self.slug, self.names[1])
            self.gallery = Gallery(self.root)
            self.assertIn(self.names[1], self.everything())

    def test_works_without_hard_links(self):
        with patch.object(os, "link", side_effect=OSError("not supported")):
            self.assertTrue(self.drop())
        self.check(reopened=True)

    def test_files_of_older_versions_are_read_and_stay_readable(self):
        self.drop()
        log = json.loads((self.folder / "_trimmed" / "log.json").read_text("utf-8"))
        self.assertEqual(set(log[0]), {"file", "ts", "mean_sim", "reason", "partner", "source", "embedding"})
        self.assertEqual(set(json.loads((self.folder / "meta.json").read_text("utf-8"))),
                         {"name", "files", "favorite", "watchlist", "notify_on_recognition", "sources"})


class PageTests(GalleryCase):
    def client(self):
        from app.webui import build_app
        processor = SimpleNamespace(audit=None, queue=queue.Queue(), events={}, min_confirmations=2, max_attempts=8,
                                    frigate=SimpleNamespace(configured=False, secure_mode=False, username="", verify_tls=False),
                                    access1=SimpleNamespace(door_names=frozenset({"door", "gate"})))
        with patch("app.webui.register_access1_routes"):
            return TestClient(build_app({"faceid": {}}, SimpleNamespace(), self.gallery, processor, self.root,
                                        Path(__file__).parents[1] / "static"))

    def test_the_pages_use_the_new_rules(self):
        self.add("door", 8, cosine=.9)
        client = self.client()
        [row] = client.get("/api/gallery-coach").json()["people"]
        self.assertEqual([item["photos"] for item in row["door_coverage"]], [8, 0])
        self.assertEqual(client.post("/api/deduplicate", json={"dry_run": True}).json()["threshold"], .90)
        for bad in ("x", 0, 2, None, "nan"):
            self.assertEqual(client.post("/api/deduplicate", json={"threshold": bad}).status_code, 400, bad)
        preview = client.post("/api/deduplicate", json={"threshold": .6, "dry_run": True}).json()
        done = client.post("/api/deduplicate", json={"threshold": .6}).json()
        self.assertEqual((preview["would_remove"], done["moved"], len(self.entry["files"])), (5, 5, 3))
        with patch.object(gallery_module, "_atomic_write_json", side_effect=OSError("full")), self.assertLogs("faceid.web", "ERROR"):
            body = {"slug": self.slug, "file": self.entry["files"][0]}
            self.assertEqual(client.post("/api/gallery-coach/set-aside", json=body).status_code, 503)
        self.assertEqual(len(self.entry["files"]), 3)
        self.assert_nothing_lost()

    def test_retired_settings_are_ignored_and_old_files_still_load(self):
        self.add("door", 6)
        client = self.client()
        value = client.get("/api/settings").json()
        self.assertNotIn("trimmed_keep", value)
        self.assertNotIn("dedupe_threshold", value["thresholds"])
        (self.root / "settings.json").write_text(json.dumps({"dedupe_threshold": .65, "trimmed_keep": 1}), "utf-8")
        answer = client.post("/api/settings", json={"dedupe_threshold": .5, "trimmed_keep": 0, "max_faces_per_person": 5}).json()
        self.assertEqual((answer["applied"], answer["trimmed"]), ({"max_faces_per_person": 5}, 1))
        saved = json.loads((self.root / "settings.json").read_text("utf-8"))
        self.assertEqual(saved, {"dedupe_threshold": .65, "trimmed_keep": 1, "max_faces_per_person": 5})   # 7.6.13 still finds its own
        self.assert_nothing_lost()

    def test_coverage_counts_photos_in_use_per_door_camera(self):
        self.add("door", 4)
        self.add("yard", 2)
        self.add("side", 2)
        self.add(None, 1)
        self.gallery.set_aside_face(self.slug, self.entry["files"][0], "")
        report = add_door_coverage(gallery_coach_report(self.gallery), self.gallery, {"gate", "door", "side"})
        [row] = report["people"]
        self.assertEqual(row["door_coverage"], [{"camera": "door", "photos": 3, "enough": True},
                                                {"camera": "gate", "photos": 0, "enough": False},
                                                {"camera": "side", "photos": 2, "enough": False}])
        self.assertEqual(row["other_photos"], 3)
        [row] = add_door_coverage(gallery_coach_report(self.gallery), self.gallery, ())["people"]
        self.assertEqual((row["door_coverage"], row["other_photos"]), ([], 8))


class SuggestionTests(GalleryCase):
    """Which pictures of past visits one review looks at and offers."""

    def review(self, visits, have=()):
        import cv2
        for camera in have:
            self.add(camera)
        folder = self.root / "evidence"
        folder.mkdir()
        vectors, looked = {}, []
        for number, (camera, alike) in enumerate(visits):
            image = np.full((120, 120, 3), 60 + number, np.uint8)
            image[::2] = 200
            cv2.imwrite(str(folder / f"e{number}.png"), image)
            vectors[60 + number] = (self.faces.photo(camera, alike), number)

        def detect(image):
            key = int(image[1, 1, 0])
            if key not in vectors:
                return []
            looked.append(visits[vectors[key][1]][0])
            face = SimpleNamespace(bbox=np.array([10, 10, 110, 110], float), det_score=.9, normed_embedding=vectors[key][0],
                                   kps=np.array([[35, 45], [85, 45], [60, 66], [40, 90], [80, 90]], float))
            return [face]
        rows = [(f"e{n}", camera, 1000. - n) for n, (camera, _) in enumerate(visits)]
        con = SimpleNamespace(execute=lambda *a: SimpleNamespace(fetchall=lambda: rows))
        from contextlib import nullcontext
        audit = SimpleNamespace(_connection=lambda: nullcontext(con), evidence_path=lambda eid: folder / f"{eid}.png")
        processor = SimpleNamespace(audit=audit, min_face_quality=.35, match_thr=.5, match_margin=.08, ignore_thr=.5)
        person = self.gallery.persons()[self.slug]
        with patch("app.gallery_coach.reference_matches", return_value=True), \
                patch("app.gallery_coach.measure_face_quality",
                      return_value=SimpleNamespace(usable=True, sharpness=1., frontal=.9, pitch=0., score=.8)):
            _, offered = review_references(self.gallery, processor, SimpleNamespace(detect_faces=detect), self.slug, person, {})
        return [row["camera"] for row in offered], looked

    def test_a_camera_with_too_few_photos_gets_its_turn(self):
        offered, looked = self.review([("yard", .8)] * 30 + [("door", .8)] * 5, have=["yard"] * 3)
        self.assertEqual(looked[:5], ["door"] * 5)
        self.assertEqual(len(looked), 12)
        self.assertEqual((offered.count("door"), offered.count("yard")), (3, 3))

    def test_two_cameras_take_turns(self):
        _, looked = self.review([("gate", .8)] * 20 + [("door", .8)] * 6)
        self.assertEqual(looked[:6], ["gate", "door"] * 3)

    def test_the_same_look_is_offered_once(self):
        offered, _ = self.review([("door", .999)] * 5)
        self.assertEqual(offered, ["door"])


if __name__ == "__main__":
    unittest.main()
