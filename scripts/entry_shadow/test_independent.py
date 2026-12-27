"""Isolated gallery and model startup checks with synthetic JPEG references."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
from independent import IndependentEngine, _reference, build_gallery


def photo(path, level):
    pixels = np.full((96, 96, 3), level, np.uint8)
    ok, data = cv2.imencode(".jpg", pixels)
    assert ok
    path.write_bytes(data.tobytes())


def vector(level):
    v = np.zeros(256, np.float32)
    v[level] = 1
    return v


def detect(image):
    # The center stays unchanged on a border retry.
    h, w = image.shape[:2]
    code = int(image[h // 2, w // 2, 0])
    if code == 11 or (code == 22 and h == 96):
        return []
    return [code, code] if code == 33 else [code]


def padded_face(pad):
    return SimpleNamespace(
        bbox=np.float32([8, 10, 88, 91]) + pad,
        kps=np.float32([[22, 31], [68, 31], [47, 52], [31, 74], [66, 72]]) + pad,
    )


class ContractTest(unittest.TestCase):
    def test_preview_contract_has_no_transport_or_replay(self):
        import time

        from addon_runtime import PreviewContract
        sink = PreviewContract()
        event = {"camera": "DoorBell", "slug": "P0", "event_id": "one", "evidence_ts": time.time()-.1, "score": .8, "liveness_frames": 3,
                     "liveness_confirmed": True, "liveness_score": .9}
        self.assertFalse(hasattr(sink, "transport"))
        for change in ({"camera": "Axis"}, {"liveness_frames": 2}, {"liveness_confirmed": False}):
            with self.assertRaises(ValueError):
                sink.preview_request(dict(event, **change), 1)
        with self.assertRaises(ValueError):
            sink.preview_request(event, 0)
        body = sink.preview_request(event, 1)
        self.assertEqual(body["liveness"]["confirmed_frames"], 3)
        self.assertNotIn("P0", str(body))
        with self.assertRaises(ValueError):
            sink.preview_request(event, 1)


class IndependentGalleryTest(unittest.TestCase):
    def test_manual_exclusion_relocalization_is_only_one_negative(self):
        from independent import _pose_reference

        path = self.ignored / "manual.jpg"
        photo(path, 51)
        self.person("a", 60, 61)
        self.person("b", 70, 71)
        self.negative(77)
        bank, _ = build_gallery(self.work, self.source, self.engine, corroborate=True)
        def locate(image):
            pad = (len(image) - 96) // 2
            box = padded_face(pad)
            box.bbox = np.float32([24, 24, 72, 72]) + pad
            box.kps = np.float32([[39, 39], [57, 39], [48, 48], [42, 58], [54, 58]]) + pad
            box.det_score = .9
            return [box]

        self.engine.detect_faces.side_effect = locate
        self.engine.identity.signature.side_effect = None
        self.engine.identity.signature.return_value = vector(51)
        with patch("independent.measure_face_quality", return_value=SimpleNamespace(usable=True)):
            args = path, self.engine, bank, None, "new"
            np.testing.assert_array_equal(_pose_reference(*args, True), vector(51))
            self.assertIsNone(_pose_reference(*args, False))
            self.engine.identity.signature.return_value = vector(60)
            self.assertIsNone(_pose_reference(*args, True))
            self.engine.identity.signature.side_effect = [vector(51), vector(53)]
            self.assertIsNone(_pose_reference(*args, True))
        self.assertEqual(len(bank._ign_ids), 1)

    def test_import_resolves_only_one_independently_supported_original_face(self):
        self.person("a", 60, 61, 12, 13, 14, 15)
        self.person("b", 70, 71)
        self.negative(77)
        self.negative(16)
        self.negative(17, "other")
        yes = .8 * vector(60) + .6 * vector(61)
        alternatives = {
            12: [vector(70), yes], 13: [yes, yes], 14: [vector(60), vector(65)],
            15: [yes, vector(65)], 16: [vector(70), vector(77)], 17: [vector(77), vector(71)],
        }

        def detector(image):
            level = int(image[0, 0, 0])
            if level not in alternatives:
                return detect(image)
            faces = [padded_face(0), padded_face(1)]
            if level == 15:
                faces[0].bbox[0] = -1
            return faces

        def signature(image, face):
            if isinstance(face, int):
                return vector(face)
            self.assertEqual(image.shape[:2], (96, 96))
            return alternatives[int(image[0, 0, 0])][int(face.bbox[0]) - 8]

        self.engine.detect_faces.side_effect = detector
        self.engine.identity.signature.side_effect = signature
        reasons = {}
        g, stats = self.build(migration=True, corroborate=True, rejected=reasons)
        self.assertEqual(g._cache["P0"]["files"], ["sample0.jpg", "sample1.jpg", "sample2.jpg"])
        self.assertEqual(g._ign_ids, ["ignore77", "ignore16"])
        self.assertEqual((stats["accepted"], stats["filtered"]), (5, 2))
        self.assertEqual(sum(reasons["references"].values()), 3)
        self.assertEqual(sum(reasons["negatives"].values()), 1)

    def test_reviewed_import_only_archives_exact_rejected_set_and_rechecks_door(self):
        from addon_runtime import filehash, import_after_review, reopen

        a = self.person("a", 60, 61, 11)
        self.person("b", 70, 71)
        self.person("c", 51, 52)
        self.negative(77)
        self.negative(33, "g2")
        original = {p: p.read_bytes() for p in self.source.rglob("*") if p.is_file()}
        ref, neg = filehash(a / "sample2.jpg"), filehash(self.ignored / "ignore33.jpg")
        approve = {ref: "reference", neg: "missing_group"}
        dst = self.work / "door"
        for bad in ({}, {ref: "reference"}, {**approve, neg: "exclusion"}, {**approve, "extra": "reference"}):
            with self.assertRaises(ValueError):
                import_after_review(self.source, dst, self.engine, bad)
            self.assertFalse(dst.exists())
        # These synthetic vectors are orthogonal, so the real independent audit must veto them.
        with self.assertRaisesRegex(ValueError, "Unresolved Entry 8"):
            import_after_review(self.source, dst, self.engine, approve)
        self.assertFalse(dst.exists())
        with patch("addon_runtime.audit_references", return_value={"migration_ready": True}) as audit:
            report = import_after_review(self.source, dst, self.engine, approve)
        self.assertEqual(audit.call_count, 3)
        self.assertEqual(report["coverage"]["references"], 6)
        self.assertEqual(report["exclusion_groups"], {"original": 1, "covered": 1, "missing": 0})
        self.assertEqual(reopen(dst, 40)._ign_groups, ["g1"])
        self.assertEqual(json.loads((dst / "migration-review/archive.json").read_text())["archived"], approve)
        self.assertEqual(len(list(dst.rglob("*.jpg"))), 7)
        self.assertEqual(original, {p: p.read_bytes() for p in self.source.rglob("*") if p.is_file()})
        with self.assertRaises(ValueError):
            import_after_review(self.source, dst, self.engine, approve)

    def test_isolated_import_preserves_sources_and_separates_rejected_photos(self):
        from addon_runtime import import_gallery, reopen

        self.person("a", 60, 61, 11, 33)
        self.person("b", 70, 71)
        self.person("c", 51, 52)
        self.negative(77)
        self.negative(11, "g2")
        self.negative(33, "g3")
        before = {p: p.read_bytes() for p in self.source.rglob("*") if p.is_file()}
        dst = self.work / "trial"
        with patch("numpy.load", wraps=np.load) as load:
            report = import_gallery(self.source, dst, self.engine)
            self.assertTrue(all(self.source not in Path(c.args[0]).parents for c in load.call_args_list))
        self.assertEqual(report["review"], {"references": 2, "negatives": 2})
        self.assertEqual({p: p.read_bytes() for p in self.source.rglob("*") if p.is_file()}, before)
        self.assertEqual(len(list((dst / "migration-review").rglob("*.jpg"))), 4)
        self.assertEqual(report["exclusion_groups"]["missing"], 2)
        index = json.loads((dst / "migration-review/index.json").read_text())
        self.assertEqual(len(index), 4)
        self.assertEqual(sum(bool(row.get("missing_group")) for row in index), 2)
        g = reopen(dst, 40)
        self.assertEqual(g.embeddings("a").shape, (2, 256))
        self.assertEqual(g._ign_emb.shape, (1, 256))
        self.assertEqual(g.match_candidates(vector(60)*.8 + vector(61)*.6)[0][0], "a")
        self.assertFalse(g.match_candidates(vector(60)))
        self.assertEqual(g.match_ignored(vector(77)), 1)
        self.assertEqual(len(list((dst / "persons").rglob("*.jpg"))), 6)
        with self.assertRaises(FileExistsError):
            import_gallery(self.source, dst, self.engine)
        with self.assertRaises(ValueError):
            reopen(self.source, 40)
        with self.assertRaises(ValueError):
            g.add_face("a", np.zeros((96, 96, 3), np.uint8), np.ones(512))
        self.assertEqual(len(list((dst / "persons").rglob("*.jpg"))), 6)

    def test_recovery_only_proposes_an_unambiguous_original_after_a_complete_miss(self):
        self.person("a", 60, 61, 11, 33)
        self.person("b", 70, 71)
        self.negative(77)
        self.engine.detect_faces.side_effect = lambda image: [padded_face(14)] if image.shape[0] == 124 else detect(image)
        self.engine.identity.signature.side_effect = lambda _, face: (
            vector(60)*.8 + vector(61)*.6 if hasattr(face, "bbox") else vector(face)
        )
        g, stats = self.build(corroborate=True, migration=True)
        self.assertEqual(stats["accepted"], 5)
        self.assertEqual(g._cache["P0"]["files"], ["sample0.jpg", "sample1.jpg", "sample2.jpg"])
        self.assertEqual(g._ign_ids, ["ignore77"])

    def test_audit_withholds_the_probe_duplicates_and_owner_without_editing_gallery(self):
        from gallery_audit import audit_references

        self.person("a", 60, 61)
        self.person("b", 30, 30)
        self.person("c", 51)
        self.negative(70)
        g, stats = self.build(corroborate=True)
        # A nonmember that resembles both distinct photos of P0.
        g._cache["P2"]["emb"][0] = vector(60) * .8 + vector(61) * .6
        rows = {k: d["emb"].copy() for k, d in g._cache.items()}
        report = audit_references(g, stats)
        self.assertEqual(report["missing_second"], [1, 2])
        self.assertEqual(report["people"][1]["unique"], 1)
        self.assertEqual(report["people"][0]["supported"], 0)
        self.assertEqual(report["other_owner_hits"], 1)
        self.assertFalse(report["migration_ready"])
        self.assertEqual((g.checked, g.vetoed), (0, 0))
        self.assertEqual(len(g._ign_ids), 1)
        for slug, arr in rows.items():
            np.testing.assert_array_equal(arr, g._cache[slug]["emb"])

    def test_audit_excludes_matching_negative_and_rejects_wrong_model(self):
        from gallery_audit import audit_references

        self.person("a", 60, 61)
        self.person("b", 30, 31)
        self.person("c", 70, 71)
        self.negative(90)
        g, stats = self.build(corroborate=True)
        g._ign_emb[0] = vector(60) * .8 + vector(61) * .6
        report = audit_references(g, stats)
        self.assertEqual(report["excluded_hits"], 1)
        self.assertFalse(report["migration_ready"])
        g._cache["P0"]["emb"] = np.ones((2, 512), np.float32)
        with self.assertRaises(ValueError):
            audit_references(g, stats)

    def test_rebuild_can_account_for_every_missing_source_without_naming_anyone(self):
        self.person("alpha", 30, 11, 33)
        self.person("beta", 40)
        self.negative(70)
        self.negative(11)
        (self.ignored / "legacy.json").write_text(json.dumps({"group": "secret"}))
        rejected = {}
        _, counts = self.build(rejected=rejected)
        self.assertEqual(rejected, {
            "references": {"no_detection": 1, "multiple": 1},
            "negatives": {"no_detection": 1, "no_source": 1},
        })
        self.assertEqual((counts["accepted"], counts["filtered"]), (2, 1))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "input"
        self.ignored = self.source / "ignored"
        self.ignored.mkdir(parents=True)
        self.persons = self.source / "persons"
        self.persons.mkdir()
        self.work = Path(tmp.name) / "work"
        self.work.mkdir()
        self.engine = SimpleNamespace(
            detect_faces=Mock(side_effect=detect),
            identity=SimpleNamespace(dimensions=256, signature=Mock(side_effect=lambda _, face: vector(face))),
        )

    def person(self, slug, *levels):
        folder = self.persons / slug
        folder.mkdir()
        files = []
        for i, value in enumerate(levels):
            files.append(f"sample{i}.jpg")
            photo(folder / files[-1], value)
        (folder / "meta.json").write_text(json.dumps({"files": files, "name": slug}))
        (folder / "embeddings.npy").write_bytes(b"must not be read")
        return folder

    def negative(self, value, group="g1"):
        photo(self.ignored / f"ignore{value}.jpg", value)
        stale = {"group": group, "embedding": [1.0] * 512}
        (self.ignored / f"ignore{value}.json").write_text(json.dumps(stale))

    def recoveries(self, signatures):
        def detector(image):
            h = image.shape[0]
            if int(image[h // 2, h // 2, 0]) in signatures:
                return [] if h < 210 else [padded_face(57)]
            return detect(image)

        def signature(image, face):
            level = int(image[0, 0, 0])
            return signatures[level] if level in signatures else vector(face)

        self.engine.detect_faces.side_effect = detector
        self.engine.identity.signature.side_effect = signature

    def build(self, **kwargs):
        with patch("numpy.load", side_effect=AssertionError("loaded an incompatible cache")):
            return build_gallery(self.work, self.source, self.engine, **kwargs)

    def test_rebuilds_only_listed_references_and_keeps_native_identity_space(self):
        folder = self.person("zulu", 60)
        photo(folder / "unlisted.jpg", 80)
        self.person("alpha", 40, 50)
        self.negative(70)
        before = {p: p.read_bytes() for p in self.source.rglob("*") if p.is_file()}
        g, counts = self.build()
        self.assertEqual({p: p.read_bytes() for p in self.source.rglob("*") if p.is_file()}, before)
        self.assertEqual(self.engine.detect_faces.call_count, 4)
        self.assertEqual(self.engine.identity.signature.call_count, 4)
        self.assertEqual(counts["people"], 2)
        self.assertEqual((counts["references"], counts["accepted"]), (3, 3))
        self.assertEqual((counts["negatives"], counts["filtered"]), (1, 1))
        np.testing.assert_array_equal(g.embeddings("P0"), np.stack([vector(40), vector(50)]))
        np.testing.assert_array_equal(g.embeddings("P1"), vector(60)[None])
        self.assertEqual(g.match_candidates(vector(60))[0], ("P1", "P1", 1.0))
        self.assertEqual(g.match_ignored(vector(70)), 1.0)
        self.assertEqual(g.match_ignored(vector(60)), 0.0)
        self.assertEqual(g.match_ignored_detail(vector(70))[2], "g1")
        self.assertEqual(g._ign_emb.shape, (1, 256))
        self.assertFalse(list(self.work.rglob("*.npy")))

    def test_corroboration_preserves_original_ranking_and_limit(self):
        self.person("a", 60, 61)
        self.person("b", 30)
        self.negative(70)
        g, _ = self.build(corroborate=True)
        v = vector(60)*0.8 + vector(61)*0.6
        self.assertEqual(g.match_candidates(v, 1), [("P0", "P0", float(v[60]))])
        self.assertEqual(g.match_candidates(v, 3)[1], ("P1", "P1", 0.0))
        self.assertEqual((g.checked, g.vetoed), (2, 0))

    def test_corroboration_rejects_duplicates_and_singletons_without_promoting_runner(self):
        self.person("a", 60, 60)
        self.person("b", 30)
        self.negative(70)
        g, _ = self.build(corroborate=True)
        self.assertEqual(g.match_candidates(vector(60)*0.8 + vector(30)*0.6), [])
        self.assertIsNone(g.match(vector(30))[0])
        self.assertEqual((g.checked, g.vetoed), (2, 2))

    def test_corroboration_rechecks_original_margin_and_negative_bank(self):
        self.person("a", 60, 61)
        self.person("b", 30)
        self.negative(70)
        g, _ = self.build(corroborate=True)
        v = vector(60)*0.67 + vector(61)*0.55 + vector(30)*0.49
        self.assertEqual(g.match_candidates(v/np.linalg.norm(v)), [])
        v = vector(60)*0.58 + vector(61)*0.51 + vector(70)*0.635
        self.assertEqual(g.match_candidates(v/np.linalg.norm(v)), [])

    def test_recovery_does_not_depend_on_video_corroboration_mode(self):
        self.person("a", 60, 61)
        self.person("b", 30)
        self.negative(70)
        self.recoveries({61: vector(60)})
        g, stats = self.build(corroborate=True)
        self.assertEqual(stats["recovered_references"], 1)
        self.assertEqual(g.match_candidates(vector(60)), [])

    def test_original_bank_retries_only_empty_detections_once_and_excludes_ambiguous_images(self):
        self.person("person", 11, 22, 33)
        self.negative(33)
        self.negative(70)
        g, counts = self.build(recover=False)
        self.assertEqual((counts["references"], counts["accepted"]), (3, 1))
        self.assertEqual((counts["negatives"], counts["filtered"]), (2, 1))
        self.assertEqual(set(counts), {"people", "references", "accepted", "negatives", "filtered"})
        np.testing.assert_array_equal(g.embeddings("P0"), vector(22)[None])
        np.testing.assert_array_equal(g._ign_emb, vector(70)[None])
        self.assertEqual(self.engine.detect_faces.call_count, 7)
        self.assertEqual(self.engine.identity.signature.call_count, 2)

    def test_recovers_empty_photos_for_both_banks_from_original_pixels(self):
        self.person("alpha", 61, 60)
        self.person("other", 30)
        self.negative(70)
        self.negative(71)
        self.engine.detect_faces.side_effect = [
            [], [], [padded_face(57)], [60], [30], [70],
            [], [], [], [padded_face(96)],
        ]
        self.engine.identity.signature.side_effect = lambda im, _: vector(int(im[0, 0, 0]) // 10 * 10)
        g, counts = self.build()
        self.assertEqual([c.args[0].shape[0] for c in self.engine.detect_faces.call_args_list],
                         [96, 152, 210, 96, 96, 96, 96, 152, 210, 288])
        self.assertEqual((counts["accepted"], counts["filtered"]), (3, 2))
        self.assertEqual((counts["recovered_references"], counts["recovered_negatives"]), (1, 1))
        self.assertEqual((counts["rejected_references"], counts["rejected_negatives"]), (0, 0))
        calls = self.engine.identity.signature.call_args_list
        self.assertEqual(len(calls), 5)
        for image, face in (calls[0].args, calls[-1].args):
            self.assertEqual(image.shape, (96, 96, 3))
            np.testing.assert_array_equal(face.kps, padded_face(0).kps)
            np.testing.assert_array_equal(face.bbox, padded_face(0).bbox)
        np.testing.assert_array_equal(g.embeddings("P0"), np.stack([vector(60), vector(60)]))
        self.assertEqual(g._cache["P0"]["files"], ["memory", "memory"])
        self.assertEqual(g._ign_ids, ["N1", "N2"])
        self.assertEqual(g._ign_groups, ["g1", "g1"])
        self.assertEqual(g.match_ignored_detail(vector(70))[2], "g1")

    def test_recovered_conflicts_low_margin_and_wrong_negative_group_are_excluded(self):
        self.person("alpha", 60, 61, 62, 63)
        self.person("other", 30)
        self.negative(70)
        self.negative(71, group="other")
        self.negative(72)
        self.negative(73)
        self.recoveries({
            61: vector(30), 62: vector(70), 63: (vector(60) + vector(30)) / np.sqrt(2),
            71: vector(70), 72: vector(60), 73: (vector(70) + vector(60)) / np.sqrt(2),
        })
        rejected = {}
        g, counts = self.build(rejected=rejected)
        self.assertEqual((counts["accepted"], counts["filtered"]), (2, 1))
        self.assertEqual((counts["rejected_references"], counts["rejected_negatives"]), (3, 3))
        self.assertEqual([rejected[key]["unconfirmed"] for key in ("references", "negatives")], [3, 3])
        np.testing.assert_array_equal(g.embeddings("P0"), vector(60)[None])
        np.testing.assert_array_equal(g._ign_emb, vector(70)[None])

    def test_recovered_photos_cannot_validate_each_other(self):
        self.person("alpha", 60, 61, 62)
        self.person("other", 30)
        for level in (70, 71, 72):
            self.negative(level)
        # Both second proposals would match the first at 0.8 but score 0 on the original bank.
        self.recoveries({
            61: 0.6 * vector(60) + 0.8 * vector(62), 62: vector(62),
            71: 0.6 * vector(70) + 0.8 * vector(72), 72: vector(72),
        })
        g, counts = self.build()
        self.assertEqual((counts["accepted"], counts["filtered"]), (3, 2))
        self.assertEqual((counts["recovered_references"], counts["recovered_negatives"]), (1, 1))
        self.assertEqual((counts["rejected_references"], counts["rejected_negatives"]), (1, 1))
        self.assertAlmostEqual(g.match_candidates(vector(62))[0][2], 0.8)
        self.assertAlmostEqual(g.match_ignored(vector(72)), 0.8)

    def test_recovery_cannot_fill_a_missing_runner_up_or_original_identity(self):
        self.person("alpha", 60, 61)
        self.negative(70)
        self.negative(71)
        self.recoveries({61: vector(60), 71: vector(70)})
        _, counts = self.build()
        self.assertEqual((counts["accepted"], counts["filtered"]), (1, 1))
        self.assertEqual((counts["rejected_references"], counts["rejected_negatives"]), (1, 1))

    def test_recovered_only_person_cannot_enroll_itself(self):
        self.person("alpha", 60)
        self.person("other", 61, 62)
        self.negative(70)
        self.recoveries({61: vector(61), 62: vector(61)})
        with self.assertRaisesRegex(ValueError, "Missing person coverage"):
            self.build()

    def test_recovery_stops_on_multiple_faces_at_any_scale(self):
        path = self.source / "reference.jpg"
        photo(path, 60)
        for misses in range(4):
            with self.subTest(misses=misses):
                self.engine.detect_faces.reset_mock()
                self.engine.detect_faces.side_effect = [[]] * misses + [[padded_face(0), padded_face(0)]]
                self.assertIsNone(_reference(path, self.engine))
                self.assertEqual(self.engine.detect_faces.call_count, misses + 1)
        self.engine.identity.signature.assert_not_called()

    def test_recovery_rejects_detections_using_border_or_invalid_geometry(self):
        path = self.source / "reference.jpg"
        photo(path, 60)
        for attr, index, value in (
            ("bbox", 0, 56.9),
            ("bbox", 3, 154),
            ("bbox", 0, 146),
            ("kps", (0, 1), 56),
            ("kps", (0, 0), 58),
            ("kps", (0, 0), np.nan),
        ):
            with self.subTest(attr=attr, index=index, value=value):
                bad = padded_face(57)
                getattr(bad, attr)[index] = value
                self.engine.detect_faces.side_effect = [[], [], [bad]]
                self.assertIsNone(_reference(path, self.engine))
        self.engine.identity.signature.assert_not_called()

    def test_failed_alignment_never_triggers_another_detection(self):
        path = self.source / "reference.jpg"
        photo(path, 60)
        self.engine.detect_faces.side_effect = [[], [padded_face(28)]]
        self.engine.identity.signature.side_effect = lambda *_: None
        self.assertIsNone(_reference(path, self.engine))
        self.assertEqual(self.engine.detect_faces.call_count, 2)
        self.assertEqual(self.engine.identity.signature.call_args.args[0].shape, (152, 152, 3))

    def test_rejects_reference_path_outside_person_folder(self):
        folder = self.person("person", 40)
        self.negative(70)
        photo(self.persons / "outside.jpg", 80)
        (folder / "meta.json").write_text(json.dumps({"files": ["sample0.jpg", "../outside.jpg"]}))
        with self.assertRaises(ValueError):
            self.build()

    def test_rejects_empty_people(self):
        self.negative(70)
        with self.assertRaises(ValueError):
            self.build()

    def test_rejects_loss_of_even_one_person(self):
        self.person("alpha", 50)
        self.person("zulu", 11, 33)
        self.negative(70)
        with self.assertRaises(ValueError):
            self.build()

    def test_rejects_loss_of_all_ignore_anchors(self):
        self.person("person", 40)
        self.negative(11)
        self.negative(33)
        with self.assertRaises(ValueError):
            self.build()

    def test_vector_only_exclusion_is_counted_but_never_imported(self):
        self.person("person", 40)
        self.negative(70)
        legacy = {"group": "other", "embedding": vector(40).tolist()}
        (self.ignored / "legacy.json").write_text(json.dumps(legacy))
        g, counts = self.build()
        self.assertEqual((counts["negatives"], counts["filtered"]), (2, 1))
        self.assertEqual(g.match_ignored(vector(40)), 0.0)
        self.assertEqual(g.match_ignored(vector(70)), 1.0)

    def test_incompatible_signature_fails_before_comparison(self):
        self.person("person", 40)
        self.negative(70)
        self.engine.identity.signature.side_effect = lambda *_: np.pad(vector(40), (0, 256))
        with self.assertRaises(ValueError):
            self.build()


class IndependentEngineTest(unittest.TestCase):
    def test_full_engine_has_health_and_watchdog_without_original_backend(self):
        engine = IndependentEngine(".")
        self.assertEqual(engine.health()["model_pack"], "metrika-intel-0095")
        self.assertFalse(engine.return_due())
        self.assertFalse(engine.recovery_status()["degraded"])
        self.assertEqual(engine.running_calls(), [])

    def setUp(self):
        self.enterContext(patch("app.engine.FaceEngine.__init__", side_effect=AssertionError("default engine")))
        self.enterContext(patch("independent.ov.Core"))
        self.full, self.near = Mock(), Mock()
        self.enterContext(patch("independent.load_detectors", return_value=(self.full, self.near)))
        self.identity = self.enterContext(patch("independent.IntelIdentity")).return_value
        self.identity.session.device = "GPU"
        self.identity.session.precision = "f16"
        self.identity.session.get_providers.return_value = ["OpenVINOExecutionProvider"]
        self.check = self.enterContext(patch("independent.check_concurrency"))

    def test_only_independent_models_are_used_for_both_region_sizes_and_identity(self):
        engine = IndependentEngine(".")
        self.check.assert_called_once_with(
            self.identity.session, (self.full.d.session, self.near.d.session, self.full.point)
        )
        face = SimpleNamespace(embedding=None)
        self.full.faces.return_value = [face]
        image = np.zeros((64, 64, 3), np.uint8)
        self.assertIs(engine.detect_faces(image)[0], face)
        self.identity.get.assert_not_called()
        engine.embed_face(image, face)
        self.identity.get.assert_called_once_with(image, face)
        engine._detect_faces(image, engine._around_detector)
        self.near.faces.assert_called_once_with(image)
        with self.assertRaises(ValueError):
            engine._detect_faces(image, Mock())
        with self.assertRaises(RuntimeError):
            engine._native_failed()

    def test_recovery_is_detached_and_drops_old_generation(self):
        import time

        from app.engine_watch import EngineWatch
        engine = IndependentEngine(".")
        old = engine.identity.session.on_failure
        cpu = Mock()
        cpu.session.device, cpu.session.precision = "CPU", "f32"
        cpu.session.get_providers.return_value = ["CPU"]
        with patch("independent.IntelIdentity", return_value=cpu):
            engine.prepare_fallback()
        with engine._lock("detect"):
            old()
        self.assertEqual((engine.backend_generation, engine.native_device), (1, "CPU"))
        self.assertFalse(engine._lock._overlap)
        self.assertFalse(engine.return_due())
        engine._return_started = time.monotonic() - 720
        watcher = EngineWatch(engine, Path("."), lambda: True)
        watcher.returning = Mock()
        watcher.stuck = Mock()
        watcher.check()
        watcher.stuck.assert_not_called()
        self.assertTrue(engine.recovery_status()["stalled"])
        engine._return_started = None
        engine._return_at = 0
        engine.return_to_start_device(lambda: False)
        self.assertIs(engine.identity, cpu)
        self.check.side_effect = RuntimeError("driver")
        engine.return_to_start_device(lambda: True)
        self.assertIs(engine.identity, cpu)
        self.assertFalse(engine.return_due())
        self.check.side_effect = None
        engine._return_at = 0
        engine.return_to_start_device(lambda: True)
        self.assertEqual((engine.backend_generation, engine.native_device), (2, "GPU"))
        self.assertTrue(engine._lock._overlap)
        old()
        self.assertFalse(engine.recovery_status()["degraded"])

    def test_invalid_gpu_overlap_cannot_start_a_trial(self):
        self.check.side_effect = ValueError("concurrent output mismatch")
        with self.assertRaisesRegex(ValueError, "concurrent output mismatch"):
            IndependentEngine(".")


if __name__ == "__main__":
    unittest.main()
