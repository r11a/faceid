"""Offline buffalo_l acceptance with the InsightFace t1.jpg fixture.

Run from the repository or packaged application directory:
    python tests/check_real_models.py --model-root /path/to/insightface/cache
"""
import argparse
from contextlib import redirect_stdout
from functools import partial
from hashlib import file_digest
from io import StringIO
import json
from pathlib import Path
from shutil import copyfileobj
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile


ARCHIVE_SHA256 = "80ffe37d8a5940d59a7384c201a2a38d4741f2f3c51eef46ebb28218a7b0ca2f"
FIXTURE_SHA256 = "47f682e945b659f93a9e490b9c9c4a2a864abe64dace9e1a2893845ddfd69489"
MODELS = {
    "detection": ("det_10g.onnx", "5838f7fe053675b1c7a08b633df49e7af5495cee0493c7dcf6697200b85b5b91"),
    "recognition": ("w600k_r50.onnx", "4c06341c33c2ca1f86781dab0e829f88ad5b64be9fba56e56bc9ebdefc619e43"),
}
DET_SIZE = 640


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def verify_file(path, expected):
    require(path.is_file(), f"Missing acceptance input: {path.name}")
    with path.open("rb") as stream:
        actual = file_digest(stream, "sha256").hexdigest()
    require(actual == expected, f"SHA-256 mismatch: {path.name}")


def extract_models(archive, model_directory):
    verify_file(archive, ARCHIVE_SHA256)
    model_directory.mkdir(parents=True, exist_ok=True)
    with ZipFile(archive) as pack, TemporaryDirectory(dir=model_directory) as staging:
        for filename, digest in MODELS.values():
            staged = Path(staging) / filename
            with pack.open(filename) as source, staged.open("wb") as destination:
                copyfileobj(source, destination, length=1024 * 1024)
            verify_file(staged, digest)
        for filename, _ in MODELS.values():
            (Path(staging) / filename).replace(model_directory / filename)


def verify_backend(engine, expected, provider, device):
    health = engine.health()
    require(health["active_backend"] == expected and health["providers"] == [provider],
            f"Expected {expected} with {provider}, got {health['active_backend']}")
    actual_device = health["native_device"]
    require((actual_device.split(".")[0] if actual_device else None) == device,
            f"Expected execution device {device}, got {actual_device}")
    require(set(health["models"]) == set(MODELS) and not engine.app.addons,
            "Expected exactly SCRFD and ArcFace")
    for task, (filename, digest) in MODELS.items():
        model = health["models"][task]
        require(model["file"] == filename and model["sha256"] == digest, f"Unexpected loaded {task} model")
        require(engine.app.models[task].session.get_providers() == [provider],
                f"Unexpected provider for {task}")
    return health


def max_delta(reference, actual, shape, limit, label):
    import numpy as np

    require(reference.shape == actual.shape == shape, f"{label}: unexpected output shape")
    require(np.isfinite(reference).all() and np.isfinite(actual).all(), f"{label}: nonfinite output")
    delta = float(np.max(np.abs(reference - actual)))
    require(delta <= limit, f"{label}: maximum absolute delta {delta:.8g} exceeds {limit}")
    return delta


def compare_detector(reference, native, image, label):
    import cv2

    # Feed identical pixels to both sessions before testing their real image
    # resize, detection, decoding and NMS through FaceEngine.
    blob = cv2.dnn.blobFromImage(image, 1 / 128, (DET_SIZE, DET_SIZE), (127.5,) * 3, swapRB=True)
    outputs = []
    for engine in (reference, native):
        session = engine.app.models["detection"].session
        outputs.append(session.run(None, {session.get_inputs()[0].name: blob}))
    shapes = [(anchors, channels) for channels in (1, 4, 10) for anchors in (12800, 3200, 800)]
    return max(max_delta(ref, actual, shape, .001, f"{label} SCRFD output {index}")
               for index, (ref, actual, shape) in enumerate(zip(*outputs, shapes, strict=True)))


def compare_image(reference, native, image, count, label):
    import numpy as np
    from insightface.utils.face_align import norm_crop

    from app.native_openvino import live_detector

    result = {"faces": count, "scrfd_raw_max_delta": compare_detector(reference, native, image, label)}
    detector = native.app.det_model
    sparse = live_detector(detector)
    require(sparse is not detector, "Packaged SCRFD layout is not covered by live decoding")
    for expected, got in zip(detector.detect(image), sparse.detect(image), strict=True):
        np.testing.assert_array_equal(expected, got, err_msg=f"{label}: changed SCRFD decoding")
    detections = [sorted(engine.detect_faces(image), key=lambda face: face.bbox[0])
                  for engine in (reference, native)]
    require(len(detections[0]) == len(detections[1]) == count,
            f"{label}: expected {count} faces, got ORT={len(detections[0])}, native={len(detections[1])}")
    if not count:
        return result

    require(all(face.embedding is None for faces in detections for face in faces),
            f"{label}: detection-only calls returned embeddings")
    for field, shape, limit in (("bbox", (count, 4), .25), ("kps", (count, 5, 2), .25),
                                ("det_score", (count,), .002)):
        ref, actual = (np.array([getattr(face, field) for face in faces]) for faces in detections)
        result[f"{field}_max_delta"] = max_delta(ref, actual, shape, limit, f"{label} {field}")

    # Hold alignment fixed to isolate raw ArcFace output differences, including
    # the native adapter's handling of multiple crops in the same call.
    crops = [norm_crop(image, landmark=face.kps, image_size=112) for face in detections[0]]
    ref, actual = (engine.app.models["recognition"].get_feat(crops) for engine in (reference, native))
    result["arcface_raw_max_delta"] = max_delta(ref, actual, (count, 512), .001, f"{label} ArcFace")

    # Then let each backend embed with its own detector landmarks.
    vectors = []
    for engine, faces in zip((reference, native), detections, strict=True):
        embeddings = np.array([engine.embed_face(image, face).normed_embedding for face in faces])
        require(embeddings.shape == (count, 512) and np.isfinite(embeddings).all(),
                f"{label}: invalid recognition output")
        require(np.allclose(np.linalg.norm(embeddings, axis=1), 1, atol=1e-5, rtol=0),
                f"{label}: expected unit embeddings")
        vectors.append(embeddings)
    similarity = float(np.min(np.sum(vectors[0] * vectors[1], axis=1)))
    require(similarity >= .999, f"{label}: minimum paired cosine {similarity:.8g} below .999")
    result["paired_cosine_min"] = similarity
    result["around"] = compare_around(native, image, detections[1], label)
    return result


def compare_around(engine, image, faces, label):
    """7.6.7: the square around a followed face finds that same face at the camera's own resolution,
    unless it cuts a neighbour; then the whole picture is searched."""
    import numpy as np

    alone, cosines, moved = 0, [], []
    for face in faces:
        near, cut = engine._detect_around(image, face.bbox)
        if cut or not near:
            continue
        alone += 1
        same = min(near, key=lambda other: float(np.abs(other.bbox - face.bbox).max()))
        moved.append(float(np.abs(same.kps - face.kps).max() / (face.bbox[2] - face.bbox[0])))
        cosines.append(float(engine.embed_face(image, same).normed_embedding @ face.normed_embedding))
    require(alone, f"{label}: the square around a followed face never answered")
    require(max(moved) <= .1, f"{label}: landmarks moved by {max(moved):.3f} face widths")
    require(min(cosines) >= .9, f"{label}: a face vector changed (cosine {min(cosines):.4f})")
    return {"faces": alone, "landmarks_moved_max": max(moved), "cosine_min": min(cosines)}


def accept_models(model_root, target):
    import cv2
    import numpy as np
    import insightface
    from insightface.app import FaceAnalysis

    sys.path.insert(0, str(Path.cwd()))
    from app.engine import FaceEngine
    from app.native_openvino import PROVIDER

    fixture = Path(insightface.__file__).parent / "data/images/t1.jpg"
    verify_file(fixture, FIXTURE_SHA256)
    image = cv2.imdecode(np.frombuffer(fixture.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    require(image is not None, "Could not decode the packaged InsightFace fixture")
    cases = {
        "original": (image, 6),
        "mirrored": (cv2.flip(image, 1), 6),
        "smaller_dimmed": (cv2.convertScaleAbs(cv2.resize(image, None, fx=.7, fy=.7), alpha=.7), 6),
        "blank": (np.zeros((480, 640, 3), dtype=np.uint8), 0),
    }
    with TemporaryDirectory() as cache:
        # Redirect only the loader's startup chatter. The constructor still
        # runs its normal InsightFace/ORT and native OpenVINO setup.
        with redirect_stdout(StringIO()), patch("insightface.app.FaceAnalysis",
                                               partial(FaceAnalysis, root=str(model_root))):
            kwargs = dict(det_size=DET_SIZE, cpu_threads=2, cpu_allow_spinning=False, native_cache_dir=cache)
            reference = FaceEngine(backend="cpu", **kwargs)
            native = FaceEngine(backend=target, **kwargs)
        device = target.split("_")[-1].upper()
        verify_backend(reference, "cpu", "CPUExecutionProvider", None)
        health = verify_backend(native, target, PROVIDER, device)
        require(all(health["runtime"].values()), "Runtime version metadata unavailable")
        results = {name: compare_image(reference, native, variant, count, name)
                   for name, (variant, count) in cases.items()}
        verify_backend(native, target, PROVIDER, device)
    print(json.dumps({
        "result": "pass", "reference": "ORT CPU", "target": target, "device": health["native_device"],
        "runtime": health["runtime"], "models": health["models"], "cases": results,
    }, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-root", type=Path, required=True)
    parser.add_argument("--extract", type=Path, help="Extract the pinned v0.7 buffalo_l ZIP and verify the models")
    parser.add_argument("--target", choices=("openvino_cpu", "openvino_gpu"), default="openvino_cpu")
    args = parser.parse_args()
    root = args.model_root.resolve()
    model_directory = root / "models" / "buffalo_l"
    if args.extract is not None:
        extract_models(args.extract, model_directory)
        return
    for filename, digest in MODELS.values():
        verify_file(model_directory / filename, digest)
    accept_models(root, args.target)


if __name__ == "__main__":
    main()
