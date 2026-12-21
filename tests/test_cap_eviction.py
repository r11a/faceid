"""Going over the photo limit sets aside the most redundant photo, never a unique look or the new photo."""
import tempfile
import unittest
from pathlib import Path

import numpy as np

from app.gallery import Gallery


def _unit(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def _cluster(axis, n, seed, spread=0.25):
    """n embeddings scattered around one coordinate axis (one 'look' of a person)."""
    rng = np.random.default_rng(seed)
    base = np.zeros(512, dtype=np.float32)
    base[axis] = 1.0
    return [_unit(base + spread * rng.normal(size=512).astype(np.float32) / np.sqrt(512))
            for _ in range(n)]


IMG = np.zeros((112, 112, 3), dtype=np.uint8)


def _gallery(tmp, cap):
    return Gallery(Path(tmp), max_per_person=cap)


class CapEvictionTests(unittest.TestCase):
    def setUp(self):
        self.day = _cluster(0, 8, seed=1)        # the usual look, many near-duplicates
        self.night = _cluster(1, 6, seed=2)      # a second look (night / IR), fewer photos
        unique = np.zeros(512, dtype=np.float32)
        unique[2] = 1.0
        self.unique = unique                     # a single unusual angle

    def _files_for(self, g, slug, embs):
        entry = g._cache[slug]
        return {entry["files"][i] for i, e in enumerate(entry["emb"])
                if any(np.allclose(e, x) for x in embs)}

    def test_add_face_sets_aside_a_duplicate_of_the_usual_look(self):
        with tempfile.TemporaryDirectory() as tmp:
            g = _gallery(tmp, cap=14)
            slug = g.create_person("Mara")
            g.add_face(slug, IMG, self.unique)
            for e in self.day[:7] + self.night:
                g.add_face(slug, IMG, e)
            self.assertEqual(len(g._cache[slug]["files"]), 14)

            g.add_face(slug, IMG, self.day[7])   # one over the limit

            emb = g._cache[slug]["emb"]
            self.assertEqual(len(emb), 14)
            self.assertTrue(any(np.allclose(e, self.unique) for e in emb),
                            "a unique look must be kept")
            self.assertEqual(len(self._files_for(g, slug, self.night)), 6,
                             "the night look must be kept")
            self.assertEqual(len(self._files_for(g, slug, self.day)), 7,
                             "one near-duplicate of the usual look goes")
            [trimmed] = g.trimmed(slug)
            self.assertIn("most similar to your other photos", trimmed["reason"])

    def test_the_photo_just_added_is_never_the_one_set_aside(self):
        with tempfile.TemporaryDirectory() as tmp:
            g = _gallery(tmp, cap=14)
            slug = g.create_person("Mara")
            for e in self.day + self.night:
                g.add_face(slug, IMG, e)

            g.add_face(slug, IMG, self.day[0].copy())   # an exact duplicate, over the limit

            emb = g._cache[slug]["emb"]
            self.assertEqual(len(emb), 14)
            self.assertTrue(np.allclose(emb[-1], self.day[0]), "the new photo must stay")
            self.assertEqual(len(g.trimmed(slug)), 1)

    def test_logged_value_is_the_mean_similarity_to_all_other_photos(self):
        emb = np.stack(self.day[:6] + self.night[:2] + [self.unique])
        drop, mean_sim = Gallery._most_redundant(emb)
        others = np.delete(emb, drop, axis=0)
        self.assertAlmostEqual(mean_sim, float((others @ emb[drop]).mean()), places=5)

    def test_helper_refuses_a_single_photo(self):
        with self.assertRaises(ValueError):
            Gallery._most_redundant(np.stack(self.day[:1]))

    def test_the_most_redundant_photo_is_from_the_largest_look(self):
        emb = np.stack(self.day[:6] + self.night[:2] + [self.unique])
        self.assertIn(Gallery._most_redundant(emb)[0], range(6))
        self.assertIn(Gallery._most_redundant(emb, [7, 8])[0], (7, 8))

    def test_enforce_cap_all_uses_the_same_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            g = _gallery(tmp, cap=0)
            slug = g.create_person("Mara")
            for e in self.day + [self.unique] + self.night:
                g.add_face(slug, IMG, e)
            g.max_per_person = 14
            self.assertEqual(g.enforce_cap_all(), 1)
            emb = g._cache[slug]["emb"]
            self.assertTrue(any(np.allclose(e, self.unique) for e in emb))
            self.assertEqual(len(self._files_for(g, slug, self.night)), 6)
            self.assertEqual(len(emb), 14)

    def test_enforce_cap_all_forgets_the_source_of_a_trimmed_photo(self):
        with tempfile.TemporaryDirectory() as tmp:
            g = _gallery(tmp, cap=0)
            slug = g.create_person("Mara")
            for e in self.day + [self.unique] + self.night:
                g.add_face(slug, IMG, e, source={"camera": "front_door", "event_ts": 1.0})
            g.max_per_person = 14
            g.enforce_cap_all()
            entry = g._cache[slug]
            self.assertEqual(set(entry["sources"]), set(entry["files"]))
            name = g.trimmed(slug)[0]["file"]
            self.assertTrue(g.restore_trimmed(slug, name))
            self.assertEqual(entry["sources"][name], {"camera": "front_door", "event_ts": 1.0})

    def test_small_gallery_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            g = _gallery(tmp, cap=2)
            slug = g.create_person("Mara")
            for e in self.day[:4]:
                g.add_face(slug, IMG, e)
            self.assertEqual(len(g._cache[slug]["files"]), 3)    # 7.6.14: never below three


if __name__ == "__main__":
    unittest.main()
