"""Offline, shadow-only comparison of SCRFD + ArcFace over the same decoded video frames.

No camera clients, enrollment, gallery database, live settings, or access integration.
See docs/offline-replay.md for the replay boundaries and calibration procedure.
"""
import argparse
from collections import Counter
from contextlib import redirect_stdout
from copy import copy
from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import native_openvino
from app.decision import DecisionAccumulator, DecisionPolicy
from app.face_tracks import FaceTracker
from app.gallery import rank_candidates
from app.subject_association import local_frame_grade, usable_faces

SMALL = native_openvino.AROUND_SIZE


def local_file(path):
    if str(path).startswith(("//", "\\\\")) or "://" in str(path):
        raise ValueError("Only local files are allowed")
    path = Path(path).resolve(strict=True)
    if str(path).startswith(("//", "\\\\")) or not path.is_file():
        raise ValueError("Expected a local regular file")
    return path


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_references(path):
    if not path:
        return {}
    refs = {}
    with np.load(local_file(path), allow_pickle=False) as data:
        for alias in sorted(data.files):
            if not re.fullmatch(r"p[0-9]{1,6}", alias) or alias in refs:
                raise ValueError("Expected unique pseudonyms p0, p1, ...")
            vectors = data[alias]
            if (vectors.ndim != 2 or vectors.shape[1] != 512 or not len(vectors)
                    or vectors.dtype.kind != "f" or not np.isfinite(vectors).all()
                    or not np.allclose(np.linalg.norm(vectors, axis=1), 1, rtol=0, atol=1e-4)):
                raise ValueError("Expected Nx512 unit embeddings")
            refs[alias] = dict(name=alias, emb=vectors.astype(np.float32), files=range(len(vectors)))
    if not refs:
        raise ValueError("Empty references")
    return refs


def frames(path, limit):
    """Require local video containers, never URLs, devices or text playlists."""
    with path.open("rb") as src:
        magic = src.read(12)
    if not ((magic[:4] == b"RIFF" and magic[8:12] == b"AVI ") or magic[4:8] == b"ftyp"
            or magic.startswith(b"\x1aE\xdf\xa3")):
        raise ValueError("Expected AVI, MP4, MKV or WebM")
    stream = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
    try:
        fps = stream.get(cv2.CAP_PROP_FPS)
        if not stream.isOpened() or not math.isfinite(fps) or not 0 < fps <= 240:
            raise ValueError("A readable constant-rate clip with a valid frame rate is required")
        for index in range(limit):
            ok, image = stream.read()
            if not ok:
                if not index:
                    raise ValueError("No decoded frames")
                break
            yield index, index / fps, image
    finally:
        stream.release()


def quantize(core, detector, calibration, count, scratch):
    import nncf
    import openvino as ov

    # Capture SCRFD's own padded/normalized input. Do not calibrate on scored frames.
    samples = []
    view = copy(detector)

    def collect(image, _threshold):
        samples.append(view._prepare_input_blob(image, (SMALL, SMALL)))
        return [], [], []

    view.forward = collect
    for _, _, image in frames(calibration, count):
        view.detect(image, input_size=(SMALL, SMALL))
    graph = core.read_model(str(detector.model_file))
    graph.reshape([1, 3, SMALL, SMALL])
    graph = nncf.quantize(graph, nncf.Dataset(samples), subset_size=len(samples))
    quantizers = sum(op.get_type_name() == "FakeQuantize" for op in graph.get_ops())
    if not quantizers:
        raise RuntimeError("Calibration produced no quantizers")
    path = Path(scratch) / "shadow.xml"
    ov.save_model(graph, path, compress_to_fp16=False)
    return path, {"samples": len(samples), "quantizers": quantizers, "nncf": nncf.__version__}


def models(args, scratch):
    import onnxruntime as ort
    import openvino as ov
    from insightface.model_zoo import get_model

    core, config = native_openvino._core(args.device, scratch, 2, "f16")
    core.set_property({"ENABLE_MMAP": False})  # allow ephemeral IR removal on Windows
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    paths = [local_file(args.models / f) for f in ("det_10g.onnx", "w600k_r50.onnx")]
    detector, identity = [get_model(str(f), providers=["CPUExecutionProvider"], download=False,
                                    sess_options=options) for f in paths]
    metadata = {"openvino": ov.__version__, "model_sha256": [digest(p) for p in paths]}
    identity.prepare(0)
    identity.session = native_openvino.NativeSession(core, identity, args.device, (1, 3, 112, 112), config)
    metadata.update(device=identity.session.device, precision_hint=identity.session.precision)
    for _ in range(native_openvino.WARMUP_RUNS):
        native_openvino._warm_up(identity.session, (1, 3, 112, 112))

    def compile_detector(size, model_path):
        view = copy(detector)
        view.model_file = str(model_path)
        view.prepare(0, input_size=(size, size))
        view.static_shape_sessions = False
        shape = (1, 3, size, size)
        view.session = native_openvino.NativeSession(core, view, args.device, shape, config)
        for _ in range(native_openvino.WARMUP_RUNS):
            native_openvino._warm_up(view.session, shape)
        return native_openvino.live_detector(view) if args.device.startswith("GPU") else view

    variants = {"baseline": compile_detector(640, paths[0]), "small": compile_detector(SMALL, paths[0])}
    if args.calibration:
        xml, info = quantize(core, detector, args.calibration, args.calibration_frames, scratch)
        variants["small_int8"] = compile_detector(SMALL, xml)
        graph = variants["small_int8"].session.compiled.get_runtime_model()
        info["runtime_int8_ops"] = sum(
            "runtimePrecision" in op.get_rt_info()
            and str(op.get_rt_info()["runtimePrecision"].value).lower() in ("i8", "u8", "int8", "uint8")
            for op in graph.get_ops())
        metadata["int8"] = info
    return variants, identity, metadata


def detect(detector, image):
    from insightface.app.common import Face

    boxes, points = detector.detect(image)
    return [Face(bbox=box[:4], det_score=box[4], kps=kps)
            for box, kps in zip(boxes, points, strict=True)]


class Replay:
    """Each detector has its own tracking and evidence, even when fed the same frames."""

    def __init__(self, detector, identity, refs, min_face_px, top_k, policy):
        self.detector, self.identity, self.refs = detector, identity, refs
        self.minimum, self.top_k, self.policy = min_face_px, top_k, policy
        self.tracker = FaceTracker()
        self.votes = {}
        self.samples = []
        self.detector_ms, self.total_ms = [], []

    def observe(self, index, seconds, image):
        started = perf_counter()
        found = detect(self.detector, image)
        self.detector_ms.append((perf_counter() - started) * 1000)
        usable = usable_faces(image, found, {}, min_face_px=self.minimum, min_quality=.35, hour=12)
        for face, _ in usable:
            self.identity.get(image, face)
        row = {"index": index, "at_ms": round(seconds * 1000, 2), "detected": len(found),
               "usable": len(usable), "grades": sorted(local_frame_grade(q) or "unavailable" for _, q in usable)}
        if self.refs:
            assigned, _ = self.tracker.update([face for face, _ in usable], seconds)
            # A missing or ambiguous observation must not carry votes between encounters.
            present = {}
            statuses, confirmed = [], []
            for track, face in assigned:
                votes = self.votes.get(track) or DecisionAccumulator(self.policy)
                match = rank_candidates(self.refs, face.normed_embedding, self.top_k)
                alias, _, score = match[0]
                second, _, runner_up_score = match[1] if len(match) > 1 else (None, None, 0.)
                verdict = votes.add(key=str(index), slug=alias, person=alias, score=score,
                                    runner_up=second, runner_up_score=runner_up_score,
                                    ignore_score=0., ignore_group=None)
                statuses.append(verdict.status)
                if verdict.status == "recognized":
                    confirmed.append(alias)
                present[track] = votes
            self.votes = present
            row.update(statuses=sorted(statuses), confirmed=sorted(confirmed))
        self.samples.append(row)
        self.total_ms.append((perf_counter() - started) * 1000)

    def report(self):
        def times(values):
            return {"median_ms": round(float(np.median(values)), 3),
                    "p95_ms": round(float(np.percentile(values, 95, method="inverted_cdf")), 3)}

        def first(field):
            return next((row["at_ms"] for row in self.samples if row.get(field)), None)

        return {"detector": times(self.detector_ms), "processing": times(self.total_ms),
                "first_usable_ms": first("usable"), "first_confirmation_ms": first("confirmed"),
                "grades": dict(Counter(g for row in self.samples for g in row["grades"])),
                "frames": self.samples}


def differences(base, trial):
    changed = Counter()
    for before, after in zip(base, trial, strict=True):
        if (before["index"], before["at_ms"]) != (after["index"], after["at_ms"]):
            raise ValueError("Replay timestamps differ")
        if before["detected"] != after["detected"]:
            changed["different_face_count"] += 1
        if before["usable"] > after["usable"]:
            changed["fewer_usable_faces"] += 1
        if before["usable"] < after["usable"]:
            changed["more_usable_faces"] += 1
        if before["grades"] != after["grades"]:
            changed["different_grades"] += 1
        if before.get("statuses") != after.get("statuses"):
            changed["different_verdicts"] += 1
        if before.get("confirmed") != after.get("confirmed"):
            changed["different_confirmed_identities"] += 1
            if before.get("confirmed"):
                changed["lost_or_changed_confirmation"] += 1
            if after.get("confirmed"):
                changed["new_or_changed_confirmation"] += 1
    return dict(changed)


def run(args):
    args.video = local_file(args.video)
    video_hash = digest(args.video)
    calibration_hash = None
    if args.calibration:
        args.calibration = local_file(args.calibration)
        calibration_hash = digest(args.calibration)
        if calibration_hash == video_hash:
            raise ValueError("Use an independent calibration video")
    refs = read_references(args.references)
    policy = DecisionPolicy()
    inputs = {"video_sha256": video_hash, "calibration_sha256": calibration_hash,
              "reference_sha256": digest(args.references) if refs else None,
              "policy": asdict(policy), "min_face_px": args.min_face_px, "top_k": args.top_k}
    with TemporaryDirectory(prefix="faceid-offline-") as scratch:
        detectors, identity, runtime = models(args, scratch)
        runs = {key: Replay(det, identity, refs, args.min_face_px, args.top_k, policy)
                for key, det in detectors.items()}
        order = list(runs.values())
        for index, seconds, image in frames(args.video, args.max_frames):
            for arm in order:
                arm.observe(index, seconds, image)
            order.append(order.pop(0))  # rotate the first run for each decoded frame
        results = {name: arm.report() for name, arm in runs.items()}
    compared = {name: differences(results["baseline"]["frames"], result["frames"])
                for name, result in results.items() if name != "baseline"}
    if "small_int8" in results:
        compared["int8_vs_same_size"] = differences(results["small"]["frames"], results["small_int8"]["frames"])
    if args.previous:
        previous = json.loads(local_file(args.previous).read_text(encoding="utf-8"))
        if previous["inputs"] != inputs or previous["runtime"]["model_sha256"] != runtime["model_sha256"]:
            raise ValueError("Replay input mismatch")
        if previous["runtime"].get("int8", {}).get("samples") != runtime.get("int8", {}).get("samples"):
            raise ValueError("Calibration sample count differs")
        if previous["variants"].keys() != results.keys():
            raise ValueError("Replay variants differ")
        for name, result in results.items():
            compared["previous_" + name] = differences(previous["variants"][name]["frames"], result["frames"])
    return {"mode": "offline_shadow_only", "inputs": inputs, "runtime": runtime,
            "variants": results, "changed_frames": compared}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=Path, required=True, help="Local buffalo_l folder")
    parser.add_argument("--device", default="CPU", choices=("CPU", "GPU", "GPU.0", "GPU.1"))
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--calibration", type=Path, help="Separate clip enables the INT8 shadow comparison")
    parser.add_argument("--calibration-frames", type=int, default=64)
    parser.add_argument("--references", type=Path, help="Optional offline NPZ with pseudonymous unit vectors")
    parser.add_argument("--previous", type=Path, help="Check a prior report with the same inputs")
    parser.add_argument("--min-face-px", type=int, default=48, help="Effective offline pixel floor for this clip")
    parser.add_argument("--top-k", type=int, default=1)
    parser.add_argument("--max-frames", type=int, default=1200)
    args = parser.parse_args()
    if not (1 <= args.max_frames <= 10000 and 1 <= args.calibration_frames <= 256
            and 1 <= args.min_face_px and 1 <= args.top_k):
        parser.error("Invalid frame limits or replay parameters")

    os.environ["OPENVINO_TELEMETRY_OPTOUT"] = "1"
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "protocol_whitelist;file"
    with redirect_stdout(sys.stderr):
        report = run(args)
    print(json.dumps(report, allow_nan=False, sort_keys=True))


if __name__ == "__main__":
    main()
