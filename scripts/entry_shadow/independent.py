"""An isolated Metrika + Intel trial. The caller supplies only read-only reference images."""

import json
import logging
import time
from collections import Counter
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import openvino as ov
from app.decision import DecisionAccumulator, DecisionPolicy
from app.engine import RETURN_AFTER, FaceEngine
from app.gallery import Gallery
from app.hardware import auto_cpu_threads, cpu_budget
from app.quality import measure_face_quality
from candidate import EXPECTED as DETECTION
from candidate import check_concurrency, load_detectors
from entry import EntryDetail
from intel_identity import EXPECTED as IDENTITY
from intel_identity import IntelIdentity


class IndependentEngine(FaceEngine):
    """Reuse scheduling, region selection and timing without constructing FaceAnalysis."""

    restart_stalled_recovery = False
    model_pack = "metrika-intel-0095"

    def __init__(self, model_dir, *, overlap=True):
        start = time.perf_counter()
        core = ov.Core()
        self._init_scheduler()
        self.backend_generation = 0
        self._model_dir = model_dir
        self._standby = None
        self.det_size = 640
        self.full, self._around_detector = load_detectors(core, model_dir)
        self.identity = IntelIdentity(core, model_dir)
        self.app = SimpleNamespace(models={"recognition": self.identity}, get=self._all_faces)
        session = self.identity.session
        self.native_device, self.native_precision = session.device, session.precision
        self.providers = session.get_providers()
        runners = (self.full.d.session, self._around_detector.d.session, self.full.point)
        session.async_mode = True
        if overlap:
            check_concurrency(session, runners)
        self._home_overlap = self._lock._overlap = overlap
        self.backend = "openvino_gpu"
        self.gpu_precision = self.native_precision
        self.openvino_devices = [self.native_device]
        self.available_providers = list(self.providers)
        self.cpu_budget = cpu_budget()
        self.cpu_threads = auto_cpu_threads(self.cpu_budget)
        self.cpu_allow_spinning = self.cpu_tuning_applied = False
        self.fallback_reason = None
        self.models = {
            task: {"file": name, "sha256": digest, "providers": self.available_providers}
            for task, name, digest in (
                ("detection", "met-medium.onnx", DETECTION["met-medium.onnx"]),
                ("landmarks", "point.bin", DETECTION["point.bin"]),
                ("recognition", "retail.bin", IDENTITY["retail.bin"]),
            )
        }
        self.runtime = {p: version(p) for p in ("openvino", "onnxruntime", "insightface")}
        self._bind_failures()
        self.startup_seconds = time.perf_counter() - start

    def _search(self, bgr, around, whole):
        faces, full = super()._search(bgr, around, whole)
        if (not full or not whole or not isinstance(around, EntryDetail)
                or len(around) != 1 or len(faces) != 1 or not self._at(faces[0], around[0])):
            return faces, full
        # Re-measure a marginal proposal from original pixels. Never enlarge
        # the box, pick the largest result or run identity on both proposals.
        face = faces[0]
        gates = {}
        q = measure_face_quality(bgr, face, min_face_px=around.minimum,
                                 min_quality=around.quality, diagnostics=gates)
        if (not gates.get("size_rejected") or gates["detection_rejected"] or gates["score_rejected"]
                or not around.near(q.face_px, around.minimum)):
            return faces, full
        detail, cut = self._detect_around(bgr, face.bbox)
        if (cut or len(detail) != 1 or not self._at(detail[0], face.bbox)
                or not self._at(face, detail[0].bbox) or not self._at(detail[0], around[0])):
            return faces, full
        # The observer repeats the current camera's own quality and ROI checks
        # and runs the complete recognition and liveness path exactly once.
        if measure_face_quality(bgr, detail[0], min_face_px=around.minimum, min_quality=around.quality).usable:
            return detail, full
        return faces, full

    def _detect_faces(self, bgr, detector=None):
        if detector is not None and detector is not self._around_detector:
            raise ValueError("Unexpected detector")
        return (detector or self.full).faces(bgr)

    def _all_faces(self, bgr):
        faces = self._detect_faces(bgr)
        for face in faces:
            self.identity.get(bgr, face)
        return faces

    def prepare_fallback(self):
        # Only the isolated add-on prewarms the same three models on the CPU.
        core = ov.Core()
        self._standby = (*load_detectors(core, self._model_dir, "CPU"), IntelIdentity(core, self._model_dir, "CPU"))
        self._home = ("GPU", "f16", None)

    def _bind_failures(self):
        generation = self.backend_generation

        def failed():
            if generation == self.backend_generation:
                self._native_failed()

        for runner in (self.full.d.session, self._around_detector.d.session, self.full.point, self.identity.session):
            runner.on_failure = failed

    def _publish(self, models, overlap):
        self.full, self._around_detector, self.identity = models
        self.app.models["recognition"] = self.identity
        session = self.identity.session
        self.native_device, self.native_precision = session.device, session.precision
        self.providers = session.get_providers()
        self.available_providers = list(self.providers)
        self.openvino_devices = [self.native_device]
        for entry in self.models.values():
            entry["providers"] = self.available_providers
        self._lock._overlap = overlap
        self.backend_generation += 1
        self._bind_failures()

    def _native_failed(self):
        if self._standby is None or self.native_device == "CPU":
            raise RuntimeError("No alternate device available")
        if self._lock.drain_on_failure():
            self._publish(self._standby, False)
            self.fallback_reason = "GPU inference failed"
            self._return_at = time.monotonic() + RETURN_AFTER

    def return_to_start_device(self, idle):
        if not self.return_due() or self._return_started is not None or not idle():
            return False
        generation = self.backend_generation
        self._return_started = time.monotonic()
        try:
            ready = IndependentEngine(self._model_dir, overlap=self._home_overlap)
        except Exception:
            logging.getLogger("faceid.engine").exception("GPU probe failed. Keeping CPU")
            self._return_at = time.monotonic() + RETURN_AFTER
            return False
        finally:
            self._return_started = None
        try:
            with self.background_work(timeout=1), self._lock("return"):
                if generation != self.backend_generation or not idle():
                    self._return_at = time.monotonic() + RETURN_AFTER
                    return False
                self._publish((ready.full, ready._around_detector, ready.identity), self._home_overlap)
                self._return_at = self.fallback_reason = None
                return True
        except TimeoutError:
            self._return_at = time.monotonic() + RETURN_AFTER
            return False


def _checked(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or linked reference file")
    return path


def _recovered_face(face, pad, shape):
    # The border may help the detector, but cannot supply evidence for identity.
    height, width = shape[:2]
    box = np.asarray(face.bbox, dtype=np.float32) - pad
    points = np.asarray(face.kps, dtype=np.float32) - pad
    if box.shape != (4,) or points.shape != (5, 2):
        return None
    x1, y1, x2, y2 = box
    if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
        return None
    if not np.all((points >= box[:2]) & (points < box[2:])):
        return None
    return SimpleNamespace(kps=points, bbox=box)


def _reference(path, engine, *, recover=True, deferred=None, rejected=None, migration=False):
    def reject(reason):
        if rejected is not None:
            rejected[reason] += 1

    image = cv2.imdecode(np.frombuffer(_checked(path).read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return reject("unreadable")
    # Preserve both original attempts exactly. Only retry a complete miss.
    scales = (0, 0.3, 0.6, 1.0) if recover else (0, 0.3)
    if migration and recover:
        scales += (0.15, 0.45, 0.8, 1.4, 0.1, 0.2, 0.5, 1.2, 1.6, 2.0, 2.5)
    for scale in scales:
        pad = int(scale * max(image.shape[:2]))
        if scale > 1.4 and max(image.shape[:2]) + 2 * pad > 4096:
            continue
        sample = (
            cv2.copyMakeBorder(image, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=(40, 40, 40))
            if pad else image
        )
        faces = engine.detect_faces(sample)
        if not faces:
            continue
        if len(faces) != 1:
            if migration and recover and deferred is not None:
                proposals = []
                for detected in faces:
                    if not hasattr(detected, "bbox") or not hasattr(detected, "kps"):
                        continue
                    original = _recovered_face(detected, pad, image.shape)
                    if original is None:
                        continue
                    signature = engine.identity.signature(image, original)
                    if signature is not None:
                        _validate_signature(signature)
                        proposals.append(signature)
                if proposals:
                    deferred.append(tuple(proposals))
                    return None
            return reject("multiple")
        face = faces[0]
        if scale not in (0, 0.3):
            face = _recovered_face(face, pad, image.shape)
            if face is None:
                return reject("outside_original")
            sample = image
        vector = engine.identity.signature(sample, face)
        break
    else:
        return reject("no_detection")
    if vector is None:
        return reject("no_signature")
    _validate_signature(vector)
    if scale not in (0, 0.3) and deferred is not None:
        deferred.append(vector)
        return None
    return vector


def _validate_signature(vector):
    if vector.shape != (IntelIdentity.dimensions,) or not np.isclose(np.linalg.norm(vector), 1):
        raise ValueError("Unexpected reference signature")


def _verdict(policy, candidates, ignore_score, best_group):
    (slug, name, score), (_, runner, second) = candidates[:2]
    # One observation per photo. Never simulate repeated confirmations.
    return DecisionAccumulator(policy).add(
        key="reference", slug=slug, person=name, score=score,
        runner_up=runner, runner_up_score=second,
        ignore_score=ignore_score, ignore_group=best_group,
    )


def _agrees(gallery, policy, vector, owner, group):
    # Freeze enrollment across trial arms. The optional veto is for video only.
    candidates = Gallery.match_candidates(gallery, vector)
    if len(candidates) < 2:
        return False  # Never substitute a zero score for a missing runner-up.
    ignore_score, _, best_group = gallery.match_ignored_detail(vector)
    decision = _verdict(policy, candidates, ignore_score, best_group)
    if owner is not None:
        return decision.status == "recognized_candidate" and decision.slug == owner
    return decision.status == "ignored_candidate" and best_group == group


class CorroboratedGallery(Gallery):
    """Isolated trial veto. Never promote a runner-up or contribute extra votes."""

    dimensions = IntelIdentity.dimensions
    checked = 0
    vetoed = 0

    def match_candidates(self, embedding, limit=2):
        if self.top_k != 1:
            raise ValueError("The corroboration trial requires the original max score")
        with self._lock:
            candidates = super().match_candidates(embedding, max(2, limit))
            if len(candidates) < 2:
                return []
            ignore, _, group = self.match_ignored_detail(embedding)
            policy = getattr(self, "policy", None) or DecisionPolicy()
            if _verdict(policy, candidates, ignore, group).status == "recognized_candidate":
                self.checked += 1
                slug, name, _ = candidates[0]
                scores = self._cache[slug]["emb"] @ embedding
                # Exclude ties as well. Duplicating the winning photo is not corroboration.
                rest = scores[scores < scores.max()]
                if not len(rest) or _verdict(
                    policy, [(slug, name, float(rest.max())), candidates[1]], ignore, group
                ).status != "recognized_candidate":
                    self.vetoed += 1
                    return []
            return candidates[:max(1, int(limit))]


def _pose_reference(path, engine, gallery, owner, group, singleton):
    """Migration only. Localize one face, then align exclusively from original pixels."""
    image = cv2.imdecode(np.frombuffer(_checked(path).read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return None
    h, w = image.shape[:2]
    policy = DecisionPolicy()
    views = []
    for angle in (0, -20, 20, -35, 35, -50, 50):
        for scale in (.15, .3, .6, 1, 1.4, 2, 2.5):
            pad = int(max(h, w) * scale)
            if max(h, w) + 2 * pad > 4096:
                continue
            transform = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1)
            transform[:, 2] += pad
            frame = cv2.warpAffine(image, transform, (w + 2 * pad, h + 2 * pad), borderValue=(40, 40, 40))
            faces = engine.detect_faces(frame)
            if len(faces) > 1:
                return None
            if not faces or not hasattr(faces[0], "det_score"):
                continue
            detected = faces[0]
            left, top, right, bottom = detected.bbox
            back = cv2.invertAffineTransform(transform)
            corners = np.float32([[[left, top], [right, top], [left, bottom], [right, bottom]]])
            box = cv2.transform(corners, back)[0]
            points = cv2.transform(np.float32([detected.kps]), back)[0]
            raw = SimpleNamespace(kps=points, bbox=np.r_[box.min(0), box.max(0)])
            face = _recovered_face(raw, 0, image.shape)
            if face is None:
                continue
            face.det_score = detected.det_score
            if not measure_face_quality(image, face).usable:
                continue
            vector = engine.identity.signature(image, face)
            if vector is None:
                continue
            _validate_signature(vector)
            if singleton:
                # Manual exclusion only. A second localization tests stability,
                # never a second reference or a vote for an identity.
                candidates = Gallery.match_candidates(gallery, vector)
                if len(candidates) < 2 or candidates[0][2] >= policy.unknown_threshold:
                    return None
                if gallery.match_ignored_detail(vector)[0] >= policy.ignore_threshold:
                    return None
            elif not _agrees(gallery, policy, vector, owner, group) or (
                    owner is not None and not gallery.match_candidates(vector)):
                return None
            if views:
                first, original = views[0]
                if (not np.all((points >= original[:2]) & (points < original[2:]))
                        or float(first @ vector) < policy.ignore_threshold):
                    return None
                return first
            views.append((vector, face.bbox))
            break
    return None


def _validate_recoveries(gallery, pending, stats, retry=None):
    # Evaluate every proposal before either bank changes. Even a successful
    # recovery must not help another one pass its identity check.
    policy = DecisionPolicy()
    stats.update(recovered_references=0, rejected_references=0,
                 recovered_negatives=0, rejected_negatives=0)
    approved = []
    for owner, group, proposal, filename in pending:
        kind = "references" if owner is not None else "negatives"
        # A multi-face crop needs one unambiguous match to its recorded owner
        # (two original photos) or its exact exclusion group. Never rank faces.
        multiple = isinstance(proposal, tuple)
        options = proposal if multiple else (() if proposal is None else (proposal,))
        matches = [
            v for v in options if _agrees(gallery, policy, v, owner, group)
            and (not multiple or owner is None or (
                isinstance(gallery, CorroboratedGallery) and gallery.match_candidates(v)
            ))
        ]
        if not matches and retry and not multiple:
            extra = retry(owner, group, filename)
            if extra is not None:
                matches.append(extra)
        if len(matches) == 1:
            approved.append((owner, group, matches[0], filename))
            stats["recovered_" + kind] += 1
        else:
            stats["rejected_" + kind] += 1
    negatives = []
    for owner, group, vector, filename in approved:
        if owner is not None:
            entry = gallery._cache[owner]
            entry["emb"] = np.vstack((entry["emb"], vector))
            entry["files"].append(filename or "memory")
            stats["accepted"] += 1
        else:
            negatives.append(vector)
            stats["filtered"] += 1
            gallery._ign_ids.append(filename or "N" + str(stats["filtered"]))
            gallery._ign_groups.append(group)
    if negatives:
        gallery._ign_emb = np.vstack((gallery._ign_emb, np.stack(negatives)))


def build_gallery(folder, source, engine, *, recover=True, corroborate=False, rejected=None, migration=False):
    """Rebuild both positive and exclusion banks. Never load or persist cached vectors."""
    folder, source = Path(folder), Path(source)
    for path in (source, source / "persons", source / "ignored"):
        if path.is_symlink() or not path.is_dir():
            raise ValueError("Invalid gallery source")
    scratch = folder / "intel-only"
    scratch.mkdir(mode=0o700, exist_ok=False)
    gallery = (CorroboratedGallery if corroborate else Gallery)(scratch, top_k=1)
    rejected_refs, rejected_ign = Counter(), Counter()
    stats = {"people": 0, "references": 0, "accepted": 0, "negatives": 0, "filtered": 0}
    owners = {}
    pending = []
    for person in sorted((source / "persons").iterdir()):
        if person.is_symlink():
            raise ValueError("Linked gallery entry")
        if not person.is_dir():
            continue
        data = json.loads(_checked(person / "meta.json").read_text(encoding="utf8"))
        files = data.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError("Missing reference manifest")
        rows, names = [], []
        code = "P" + str(stats["people"])
        owners[code] = person
        for name in files:
            if (not isinstance(name, str) or not name.endswith(".jpg")
                    or any(char in name for char in ("/", "\\", ":", "\x00"))):
                raise ValueError("Unsafe reference name")
            deferred = []
            vector = _reference(person / name, engine, recover=recover, deferred=deferred,
                                rejected=rejected_refs, migration=migration)
            pending.extend((code, None, v, name if migration else None) for v in deferred)
            stats["references"] += 1
            if vector is not None:
                rows.append(vector)
                names.append(name if migration else "memory")
        if not rows or len(set(files)) != len(files):
            raise ValueError("Missing person coverage or duplicated file")
        gallery._cache[code] = {"name": code, "emb": np.stack(rows), "files": names}
        stats["accepted"] += len(rows)
        stats["people"] += 1
    pose_misses = {}
    negative_meta = {}
    negatives = []
    for path in sorted((source / "ignored").glob("*.json")):
        meta = json.loads(_checked(path).read_text(encoding="utf8"))
        group = meta.get("group")
        negative_meta[path.stem] = (group, meta.get("auto", False))
        if not isinstance(group, str) or not group:
            raise ValueError("Missing exclusion group")
        stats["negatives"] += 1
        image = path.with_suffix(".jpg")
        if not image.exists() and not image.is_symlink():
            rejected_ign["no_source"] += 1
            continue  # Some learned exclusions have only a legacy vector. Count the loss.
        deferred = []
        failures = Counter()
        vector = _reference(image, engine, recover=recover, deferred=deferred,
                            rejected=failures, migration=migration)
        if migration and corroborate and recover and failures.keys() & {"outside_original", "no_detection"}:
            deferred.append(None)
            pose_misses[path.stem] = next(iter(failures))
        else:
            rejected_ign.update(failures)
        pending.extend((None, group, v, path.stem if migration else None) for v in deferred)
        if vector is not None:
            negatives.append(vector)
            gallery._ign_ids.append(path.stem if migration else "N" + str(len(negatives)))
            gallery._ign_groups.append(group)
    if not stats["people"] or not negatives:
        raise ValueError("Empty identity or exclusion bank")
    gallery._ign_emb = np.stack(negatives)
    stats["filtered"] = len(negatives)
    if pending:
        def retry(owner, group, name):
            if owner is not None:
                return _pose_reference(owners[owner] / name, engine, gallery, owner, None, False)
            singleton = counts[group] == 1 and negative_meta[name][1] is False
            return _pose_reference(source / "ignored" / (name + ".jpg"), engine, gallery, None, group, singleton)

        counts = Counter(group for group, _ in negative_meta.values())
        _validate_recoveries(gallery, pending, stats, retry if migration and corroborate else None)
        for key, reason in pose_misses.items():
            if key not in gallery._ign_ids:
                rejected_ign[reason] += 1
                stats["rejected_negatives"] -= 1
    if rejected is not None:
        for key, kept, counts in (("references", "accepted", rejected_refs), ("negatives", "filtered", rejected_ign)):
            if stats.get("rejected_" + key):
                counts["unconfirmed"] = stats["rejected_" + key]
            if sum(counts.values()) + stats[kept] != stats[key]:
                raise ValueError("Unaccounted reference")
            rejected[key] = dict(counts)
    gallery.add_ignore_anchor = gallery.save_unknown = lambda *args, **kwargs: None
    return gallery, stats
