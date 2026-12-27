"""Home Assistant 8 runtime, isolated preview and private DoorBell candidate."""

import json
import tempfile
import time
from pathlib import Path
from threading import Lock
from uuid import uuid4, uuid5

import numpy as np
from app.decision import DecisionPolicy
from app.gallery import _atomic_write_json
from candidate import filehash
from gallery_audit import audit_references
from independent import CorroboratedGallery, IndependentEngine, _checked

SPACE = IndependentEngine.model_pack
PAD_SHA256 = "fde20585635cae62ed1d41796f76b6f8bc4b92cd91ec1cf0f1bc6485d2d587a9"


class PreviewContract:
    """Ephemeral identifiers, no credentials, controller, journal, receipts or transport."""

    def __init__(self):
        self.instance = uuid4()
        self.seen = set()
        self.lock = Lock()

    def preview_request(self, event, remaining):
        from app.access1 import recognition_payload
        from app.access1_sightings import door_event_id

        now = time.time()
        stamp = event["evidence_ts"]
        expiry = min(now + remaining, stamp + 10)
        if (event.get("camera") != "DoorBell" or not event.get("slug") or not event.get("event_id")
                or event.get("liveness_confirmed") is not True or event.get("liveness_frames", 0) < 3
                or not np.isfinite([stamp, remaining, event["score"], event["liveness_score"]]).all()
                or expiry <= max(now, stamp)):
            raise ValueError("Invalid preview evidence")
        instance = str(self.instance)
        person = str(uuid5(self.instance, "person:" + event["slug"]))
        camera = str(uuid5(self.instance, "camera:DoorBell"))
        request = door_event_id(instance, event["event_id"], person, camera)
        with self.lock:
            if event["event_id"] in self.seen:
                raise ValueError("Repeated preview event")
            body = recognition_payload(instance, request, person, camera, stamp, expiry, event, "preview-only")
            json.dumps(body, allow_nan=False)
            self.seen.add(event["event_id"])
            return body


def prepare_directory(folder):
    folder = Path(folder)
    folder.mkdir(mode=0o700, exist_ok=True)
    marker = folder / "identity-space"
    if marker.is_symlink():
        raise ValueError("Invalid gallery marker")
    if not marker.exists():
        if any(folder.iterdir()):
            raise ValueError("An existing gallery must be imported into a separate directory")
        with marker.open("x", encoding="utf8") as stream:
            stream.write(SPACE)
    if marker.read_text(encoding="utf8") != SPACE:
        raise ValueError("Incompatible identity model")


def reopen(folder, cap):
    prepare_directory(folder)
    for key in ("persons", "ignored", "unknowns"):
        if (folder / key).is_symlink():
            raise ValueError("Linked data directory")
    gallery = CorroboratedGallery(folder, top_k=1, max_per_person=cap)
    expected = sum(1 for p in gallery.persons_dir.iterdir() if p.is_dir())
    ignored = sum(1 for _ in gallery.ignored_dir.glob("*.json"))
    if gallery.damaged or len(gallery._cache) != expected or len(gallery._ign_ids) != ignored:
        raise ValueError("Incomplete or incompatible gallery")
    return gallery


def _materialize(source, stage, bank):
    review = stage / "migration-review"
    review.mkdir(mode=0o700)
    missing = {"references": 0, "negatives": 0}
    index = []
    groups = set()
    covered = set(bank._ign_groups)
    directories = sorted(p for p in (source / "persons").iterdir() if p.is_dir())
    for folder, entry in zip(directories, bank._cache.values(), strict=True):
        dst = stage / "persons" / folder.name
        dst.mkdir(parents=True)
        raw = json.loads(_checked(folder / "meta.json").read_text(encoding="utf8"))
        names = entry["files"]
        meta = {k: raw[k] for k in ("name", "favorite", "watchlist", "notify_on_recognition") if k in raw}
        meta.update(files=names, sources={k: v for k, v in (raw.get("sources") or {}).items() if k in names})
        for name in raw["files"]:
            target = dst if name in names else review / "persons" / folder.name
            target.mkdir(parents=True, exist_ok=True)
            (target / name).write_bytes(_checked(folder / name).read_bytes())
            if name not in names:
                index.append({"person": folder.name, "file": name})
                missing["references"] += 1
        np.save(dst / "embeddings.npy", entry["emb"], allow_pickle=False)
        _atomic_write_json(dst / "meta.json", meta)
    indices = {k: i for i, k in enumerate(bank._ign_ids)}
    for path in sorted((source / "ignored").glob("*.json")):
        k = indices.get(path.stem)
        dst = (stage if k is not None else review) / "ignored"
        dst.mkdir(parents=True, exist_ok=True)
        src = json.loads(_checked(path).read_text(encoding="utf8"))
        obj = {"group": src["group"]}
        groups.add(src["group"])
        if k is None:
            index.append({"group": src["group"], "file": path.with_suffix(".jpg").name,
                          "missing_group": src["group"] not in covered, "source_present": path.with_suffix(".jpg").exists()})
            missing["negatives"] += 1
        else:
            obj["embedding"] = bank._ign_emb[k].tolist()
        _atomic_write_json(dst / path.name, obj)
        image = path.with_suffix(".jpg")
        if image.exists() or k is not None:
            (dst / image.name).write_bytes(_checked(image).read_bytes())
    _atomic_write_json(review / "index.json", index)
    return missing, {"original": len(groups), "covered": len(covered), "missing": len(groups - covered)}


def import_gallery(source, destination, engine):
    """Import offline into a new path. Never load a legacy vector or change a source."""
    from independent import build_gallery

    source, destination = Path(source), Path(destination)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Choose an unused destination")
    if source.resolve() in destination.resolve().parents:
        raise ValueError("Destination must be separate from the original")
    with tempfile.TemporaryDirectory(dir=destination.parent) as td:
        stage = Path(td) / "staged"
        prepare_directory(stage)
        reasons = {}
        bank, coverage = build_gallery(Path(td), source, engine, corroborate=True, migration=True, rejected=reasons)
        checks = audit_references(bank, coverage)
        missing, groups = _materialize(source, stage, bank)
        loaded = reopen(stage, 0)
        if (len(loaded._cache) != coverage["people"] or sum(len(e["emb"]) for e in loaded._cache.values())
                != coverage["accepted"] or len(loaded._ign_ids) != coverage["filtered"]
                or any(missing[k] != sum(v.values()) for k, v in reasons.items())):
            raise ValueError("Migration counts do not reconcile")
        for x, y in zip(bank._cache.values(), loaded._cache.values(), strict=True):
            if x["files"] != y["files"] or not np.array_equal(x["emb"], y["emb"]):
                raise ValueError("Reopened enrollment differs")
        for i, key in enumerate(bank._ign_ids):
            pos = loaded._ign_ids.index(key)
            if (loaded._ign_groups[pos] != bank._ign_groups[i]
                    or not np.array_equal(loaded._ign_emb[pos], bank._ign_emb[i])):
                raise ValueError("Reopened exclusion differs")
        report = {"exclusion_groups": groups, "coverage": coverage, "checks": checks, "review": missing, "reasons": reasons}
        _atomic_write_json(stage / "migration-report.json", report)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("Destination already exists")
        stage.rename(destination)
        return report



def import_after_review(source, destination, engine, approved):
    """Offline only. Keep retired images in the original installation, never in the door volume."""
    source, destination = Path(source), Path(destination)
    if (not approved or destination.exists() or destination.is_symlink()
            or source.resolve() in destination.resolve().parents):
        raise ValueError("Expected explicit review and a fresh destination")
    with tempfile.TemporaryDirectory(dir=destination.parent) as td:
        first, final = Path(td) / "audit", Path(td) / "door"
        before = import_gallery(source, first, engine)
        review = first / "migration-review"
        entries = json.loads(_checked(review / "index.json").read_text(encoding="utf8"))
        resolved = {}
        for row in entries:
            if "person" in row:
                photo = review / "persons" / row["person"] / row["file"]
                kind = "reference"
            else:
                photo = review / "ignored" / row["file"]
                kind = "missing_group" if row["missing_group"] else "exclusion"
            digest = filehash(_checked(photo))
            if digest in resolved or approved.get(digest) != kind:
                raise ValueError("Unexpected or ambiguous review item")
            resolved[digest] = kind
        if resolved != approved or len(entries) != sum(before["review"].values()):
            raise ValueError("The reviewed set changed")
        # Rebuild from original accepted JPEGs only. No old vectors, grants, or review
        # directory are imported. The normal startup audit still has to pass.
        after = import_gallery(first, final, engine)
        old, new = before["coverage"], after["coverage"]
        if (old["people"] != new["people"] or old["accepted"] != new["references"]
                or old["filtered"] != new["negatives"]
                or before["exclusion_groups"]["covered"] != after["exclusion_groups"]["original"]
                or any(after["review"].values())):
            raise ValueError("Lost additional enrollment or exclusion data")
        original = reopen(first, 0)
        active = reopen(final, 0)
        if (set(original._cache) != set(active._cache)
                or any(set(x["files"]) != set(active._cache[k]["files"]) for k, x in original._cache.items())
                or dict(zip(original._ign_ids, original._ign_groups, strict=True))
                != dict(zip(active._ign_ids, active._ign_groups, strict=True))):
            raise ValueError("Changed owner or exclusion assignment")
        verify_door_gallery(final, active)
        _atomic_write_json(final / "migration-review" / "archive.json", {
            "source_counts": old, "original_groups": before["exclusion_groups"], "archived": resolved,
        })
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("Destination already exists")
        final.rename(destination)
        return after


def _contains(roi, patch):
    # Byte equality alone. Find an anchor row, then confirm the entire patch.
    rows, cols = patch.shape[:2]
    if rows > roi.shape[0] or cols > roi.shape[1]:
        return False
    line = patch[0].tobytes()
    stride = patch.shape[2]
    for y in range(roi.shape[0] - rows + 1):
        data = roi[y].tobytes()
        offset = data.find(line)
        while offset >= 0:
            x, rem = divmod(offset, stride)
            if not rem and np.array_equal(roi[y:y+rows, x:x+cols], patch):
                return True
            offset = data.find(line, offset + 1)
    return False


def _rigid_shift(gray, old, origin, original):
    """Codec changes pixels, but independent regions may still move as one copy.

    Require the identical nonzero displacement as a unique best match for every
    quadrant. No similarity threshold and no positive evidence from this test.
    """
    import cv2

    side = old.shape[0]
    if min(gray.shape) < side:
        return False
    half = side // 2
    shift = None
    for y, x in ((0, 0), (half, half), (0, half), (half, 0)):
        window = gray[y:gray.shape[0]-half+y, x:gray.shape[1]-half+x]
        scores = cv2.matchTemplate(window, old[y:y+half, x:x+half], cv2.TM_SQDIFF)
        best, _, (dx, dy), _ = cv2.minMaxLoc(scores)
        if np.count_nonzero(scores == best) != 1:
            return False
        found = (origin[0] + dx - original[0], origin[1] + dy - original[1])
        if found == (0, 0) or (shift is not None and shift != found):
            return False
        shift = found
    return True


def distinct_live(state, image, face, sample):
    """A repeated patch cannot be a new live vote. Never turn a failed vote into a pass.

    Retain only tiny in-memory patches from the last two accepted frames of
    this track. This cannot certify a physical presentation attack detector.
    """
    if sample.get("live") is not True:
        return sample
    import cv2

    x1, y1, x2, y2 = map(int, face.bbox)
    left, top = max(0, x1), max(0, y1)
    roi = image[top:max(0, y2), left:max(0, x2)]
    h, w = roi.shape[:2]
    previous = state.setdefault("_live_patches", [])
    if min(h, w) < 32:
        return dict(sample, state="insufficient", live=None, score=None)
    x, y = w // 2, h // 2
    x0, y0 = max(0, x - 48), max(0, y - 48)
    area = roi[y0:y+48, x0:x+48]
    gray = cv2.cvtColor(area, cv2.COLOR_BGR2GRAY)
    for patch, old, original in previous:
        if _contains(roi, patch) or _rigid_shift(gray, old, (left+x0, top+y0), original):
            return dict(sample, state="duplicate_pixels", live=None, score=None)
    patch = roi[y-16:y+16, x-16:x+16].copy()
    previous.append((patch, cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY), (left+x-16, top+y-16)))
    del previous[:-2]
    return sample


def watcher_factory(source, camera, url, profile):
    from app.native_source import Watcher
    from entry import EntryWatcher

    if (profile.get("event_source") == "native" and profile.get("fast_recognition")
            and profile.get("liveness_mode") == "required" and not profile.get("native_shadow")
            and source.processor.access1 and source.processor.access1.door_camera(camera)):
        watcher = EntryWatcher(source, camera, url, profile)
        watcher.entry_start_wake = watcher.entry_quality = watcher.entry_sample_wake = True
        return watcher
    return Watcher(source, camera, url, profile)


def verify_door_gallery(data_dir, gallery):
    """Re-audit actual vectors before starting any connector in the private build."""
    report = json.loads(_checked(Path(data_dir) / "migration-report.json").read_text(encoding="utf8"))
    groups = report["exclusion_groups"]
    if (report["checks"]["migration_ready"] is not True or any(report["review"].values())
            or groups["missing"] != 0 or groups["original"] != len(set(gallery._ign_groups))
            or audit_references(gallery, report["coverage"])["migration_ready"] is not True):
        raise ValueError("Unresolved Entry 8 gallery or exclusions")


def load_runtime(data_dir, models, settings):
    from app import ENTRY8, ENTRY8_DOOR, FACE_VECTOR_SIZE
    from app.diagnostic_mode import DIAGNOSTIC_ONLY

    if not (ENTRY8 and DIAGNOSTIC_ONLY != ENTRY8_DOOR and FACE_VECTOR_SIZE == CorroboratedGallery.dimensions):
        raise RuntimeError("Wrong image for Entry 8")
    if (int(settings.get("match_top_k", 1)) != 1 or settings.get("liveness_enabled", True) is not True
            or (settings.get("openvino_gpu_precision") or "f16") != "f16"):
        raise ValueError("Unsupported preview settings")
    pad = models / "liveness.onnx"
    if (Path(settings.get("liveness_model_path") or pad) != pad or pad.is_symlink()
            or not pad.is_file() or filehash(pad) != PAD_SHA256):
        raise ValueError("The bundled Facenox PAD model is missing or failed verification")
    gallery = reopen(data_dir, int(settings.get("max_faces_per_person", 40)))
    gallery.policy = DecisionPolicy(**{k: settings[k] for k in vars(DecisionPolicy()) if k in settings})
    if ENTRY8_DOOR:
        verify_door_gallery(data_dir, gallery)
    engine = IndependentEngine(models, overlap=settings.get("openvino_gpu_overlap") is not False)
    engine.prepare_fallback()
    engine.watcher_factory = watcher_factory
    settings["liveness_model_path"] = str(pad)
    return engine, gallery
