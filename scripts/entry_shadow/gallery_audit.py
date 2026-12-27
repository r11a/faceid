"""Offline migration checks. Only counts and positional aliases leave the worker."""

from copy import copy

import numpy as np
from app.decision import DecisionPolicy
from independent import CorroboratedGallery, _verdict
from intel_identity import IntelIdentity


def _unique(rows):
    if (rows.ndim != 2 or rows.shape[1] != IntelIdentity.dimensions
            or not np.isfinite(rows).all() or not np.allclose(np.linalg.norm(rows, axis=1), 1)):
        raise ValueError("Unexpected reference space")
    return np.unique(rows, axis=0)


def _match(view, vector):
    candidates = view.match_candidates(vector)
    if len(candidates) < 2:
        return None
    ignore, _, group = view.match_ignored_detail(vector)
    vote = _verdict(DecisionPolicy(), candidates, ignore, group)
    return vote.slug if vote.status == "recognized_candidate" else None


def audit_references(gallery, stats):
    """Probe distinct enrollment photos with self-matches and exact copies removed.

    These are individual similarity checks, never liveness or entry decisions.
    Use only a frozen rebuild, with the same independent reference veto as video.
    """
    if not isinstance(gallery, CorroboratedGallery) or gallery.top_k != 1:
        raise ValueError("Expected the independent corroborated gallery")
    with gallery._lock:
        probe = copy(gallery)
        people = {slug: _unique(item["emb"]) for slug, item in gallery._cache.items()}
        ignored = _unique(gallery._ign_emb)
        refs = sum(len(item["emb"]) for item in gallery._cache.values())
        if (stats["people"] != len(people) or stats["accepted"] != refs
                or stats["filtered"] != len(gallery._ign_ids) or not len(ignored)
                or len(gallery._ign_ids) != len(gallery._ign_emb)):
            raise ValueError("Inconsistent enrollment snapshot")
        results = []
        for index, (slug, vectors) in enumerate(people.items()):
            probe._cache = {s: item for s, item in gallery._cache.items() if s != slug}
            hits = sum(_match(probe, v) is not None for v in vectors)
            supported = wrong = 0
            if len(vectors) >= 2:
                for i, v in enumerate(vectors):
                    probe._cache[slug] = {**gallery._cache[slug], "emb": np.delete(vectors, i, axis=0)}
                    winner = _match(probe, v)
                    supported += winner == slug
                    wrong += winner is not None and winner != slug
            results.append({
                "index": index, "references": len(gallery._cache[slug]["emb"]), "unique": len(vectors),
                "supported": supported, "wrong": wrong, "other_owner_hits": hits,
            })
        probe._cache = gallery._cache.copy()
        probe._ign_ids = list(range(len(ignored) - 1))
        probe._ign_groups = ["excluded"] * len(probe._ign_ids)
        excluded_hits = 0
        for i, v in enumerate(ignored):
            probe._ign_emb = np.delete(ignored, i, axis=0)
            excluded_hits += _match(probe, v) is not None

    missing_second = [p["index"] for p in results if p["unique"] < 2]
    unsupported = [p["index"] for p in results if not p["supported"]]
    wrong = sum(p["wrong"] for p in results)
    other = sum(p["other_owner_hits"] for p in results)
    complete = stats["accepted"] == stats["references"] and stats["negatives"] == stats["filtered"]
    # Eligibility to migrate the gallery is only one part of field readiness.
    return {
        "people": results, "excluded": len(ignored), "excluded_hits": excluded_hits,
        "missing_second": missing_second, "no_independent_support": unsupported,
        "wrong": wrong, "other_owner_hits": other, "complete": complete,
        "migration_ready": complete and len(people) >= 3 and not (
            missing_second or unsupported or wrong or other or excluded_hits
        ),
    }


def main():
    """Use only the read-only trial mounts, without starting the application."""
    import json
    import os
    import tempfile
    from pathlib import Path

    import cv2
    from independent import IndependentEngine, build_gallery

    if (not __debug__ or os.name != "posix" or os.getenv("SUPERVISOR_TOKEN")
            or Path("/run/docker.sock").exists() or set(os.listdir("/sys/class/net")) != {"lo"}):
        raise RuntimeError("An isolated worker is required")
    cv2.setNumThreads(1)
    with tempfile.TemporaryDirectory() as td:
        engine = IndependentEngine(Path(__file__).resolve().parent)
        if not engine.native_device.startswith("GPU") or engine.native_precision != "f16":
            raise RuntimeError("The expected GPU was not selected")
        source = Path("/samples")
        rejected = {}
        gallery, stats = build_gallery(Path(td), source, engine, corroborate=True, rejected=rejected)
        checks = audit_references(gallery, stats)
        manifests = [p / "meta.json" for p in sorted((source / "persons").iterdir()) if p.is_dir()]
        for person, path in zip(checks["people"], manifests, strict=True):
            person["original"] = len(json.loads(path.read_text(encoding="utf8"))["files"])
        checks["rejected"] = rejected
        print("audit", json.dumps({"coverage": stats, "checks": checks}, separators=(",", ":")))


if __name__ == "__main__":
    main()
