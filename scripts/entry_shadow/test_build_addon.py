"""The preview must never count identical pixels twice or package an unapproved model."""

import hashlib
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
import yaml


def test_repeated_image_is_not_a_second_live_sample():
    from addon_runtime import distinct_live
    frame = np.random.default_rng(52).integers(0, 255, (220, 240, 3), dtype=np.uint8)
    face = SimpleNamespace(bbox=[30, 30, 180, 180])
    state = {}
    good = {"live": True, "state": "live", "score": .99}
    for image, expected in [(frame, True), (frame.copy(), False), (np.roll(frame, (5, -4), (0, 1)), False),
                            (255 - frame, True), (frame, False)]:
        result = distinct_live(state, image, face, good)
        assert (result["live"] is True) == expected
    assert good["live"] is True and distinct_live({}, frame, face, good) is good
    for flag in (False, None):
        veto = {"live": flag}
        assert distinct_live(state, frame, face, veto) is veto
    assert distinct_live({}, frame, SimpleNamespace(bbox=[0, 0, 20, 20]), good)["live"] is not True


def test_rigid_reuse_after_camera_compression_and_fresh_still_subject():
    import cv2
    from addon_runtime import distinct_live
    rng = np.random.default_rng(71)
    face = SimpleNamespace(bbox=[30, 30, 180, 180])
    src = cv2.GaussianBlur(rng.integers(0, 255, (220, 230, 3), dtype=np.uint8), (5, 5), 0)
    good = {"live": True, "state": "live", "score": .99}

    def camera(im):
        return cv2.imdecode(cv2.imencode(".jpg", im)[1], cv2.IMREAD_COLOR)

    state = {}
    assert distinct_live(state, camera(src), face, good) is good
    moved = np.roll(src, (3, -5), axis=(0, 1))
    assert distinct_live(state, camera(moved), face, good)["live"] is not True
    # Real independent motion in the lower half must not be called a rigid copy.
    moved[108:] = src[108:]
    assert distinct_live(state, camera(moved), face, good) is good
    stationary = np.uint8(np.clip(src.astype(int) + rng.integers(-3, 4, src.shape), 0, 255))
    assert distinct_live(state, camera(stationary), face, good) is good


def test_door_rechecks_gallery_and_fails_closed(tmp_path):
    import addon_runtime
    folder = tmp_path / "migration-report.json"
    gallery = SimpleNamespace(_ign_groups=["group"])
    report = {"coverage": {}, "checks": {"migration_ready": True}, "review": {"negatives": 0},
                  "exclusion_groups": {"original": 1, "missing": 0}}
    with patch.object(addon_runtime, "audit_references", return_value={"migration_ready": True}) as audit:
        for field, bad in (("checks", {"migration_ready": False}), ("review", {"negatives": 1}),
                           ("exclusion_groups", {"original": 2, "missing": 1})):
            folder.write_text(json.dumps({**report, field: bad}))
            with pytest.raises(ValueError):
                addon_runtime.verify_door_gallery(tmp_path, gallery)
        folder.write_text(json.dumps(report))
        addon_runtime.verify_door_gallery(tmp_path, gallery)
        audit.return_value = {"migration_ready": False}
        with pytest.raises(ValueError):
            addon_runtime.verify_door_gallery(tmp_path, gallery)


def test_isolated_preview(tmp_path):
    import addon_runtime
    import build_addon
    import model_pack
    path = tmp_path / "addon.zip"
    allowed, docs = model_pack._inventory()
    for name in (*allowed, "liveness.onnx", "dinov2.onnx", "buffalo_l.onnx"):
        (tmp_path / name).write_bytes(name.encode())
    fake = {n: hashlib.sha256(n.encode()).hexdigest() for n in allowed}
    with pytest.raises(ValueError):
        build_addon.build(tmp_path, path)
    assert not path.exists()
    with patch.object(model_pack, "_inventory", return_value=(fake, docs)):
        with patch.object(build_addon, "FACENOX_LICENSE", "0" * 64), pytest.raises(ValueError, match="license"):
            build_addon.build(tmp_path, path)
        assert not path.exists()
        with pytest.raises(ValueError, match="liveness.onnx"):
            build_addon.build(tmp_path, path)
        assert not path.exists()
        with patch.object(addon_runtime, "PAD_SHA256", hashlib.sha256(b"liveness.onnx").hexdigest()):
            build_addon.build(tmp_path, path)
            door = tmp_path / "private.zip"
            build_addon.build(tmp_path, door, private_door=True)
    with zipfile.ZipFile(door) as z:
        cfg = yaml.safe_load(z.read("config.yaml"))
        assert cfg["slug"] == "faceid_door8" and cfg["boot"] == "manual"
        assert cfg["version"] == "8.0.1" and cfg["ingress_entry"] == "ui-8.0.1"
        assert b'VERSION = "8.0.1"' in z.read("app/__init__.py")
        assert cfg["hassio_api"] and not cfg["options"]["access1_enabled"]
        assert b"ENTRY8_DOOR = True" in z.read("app/__init__.py")
        assert b"DIAGNOSTIC_ONLY = False" in z.read("app/diagnostic_mode.py")
        assert b"/data/faceid8-door/migration-report.json" in z.read("run.sh")
        assert b"FACEID_HA_RECEIPTS" in z.read("run.sh")
    with zipfile.ZipFile(path) as z:
        assert {Path(n).name for n in z.namelist() if n.startswith("models/")} == allowed.keys() | {"liveness.onnx"}
        assert z.read("models/liveness.onnx") == b"liveness.onnx"
        assert b"Copyright 2025 John Raiven Olazo" in z.read("licenses/Facenox-LICENSE.txt")
        assert addon_runtime.PAD_SHA256.encode() in z.read("licenses/MODEL_NOTICES.md")
        assert b"Permission is hereby granted" in z.read("licenses/InsightFace-MIT.txt")
        assert b"InsightFace Contributors" in z.read("licenses/InsightFace-MIT.txt")
        assert b"insightface/data/images" in z.read("Dockerfile")
        assert b"licenses/python-packages.json" in z.read("Dockerfile")
        assert b"licenses/debian-packages.txt" in z.read("Dockerfile")
        assert b"authorized-liveness" not in z.read("run.sh")
        assert b"liveness.onnx" in z.read("licenses/manifest.sha256")
        entries = [line.split("  ") for line in z.read("licenses/manifest.sha256").decode().splitlines()]
        assert {n for _, n in entries} == {
            n for n in z.namelist() if (n.startswith(("models/", "licenses/")) or n == "LICENSE")
            and n != "licenses/manifest.sha256"
        }
        assert all(hashlib.sha256(z.read(name)).hexdigest() == digest for digest, name in entries)
        cfg = yaml.safe_load(z.read("config.yaml"))
        assert cfg["version"] == "8.0.0" and cfg["slug"] == "faceid_entry8" and cfg["boot"] == "manual"
        assert b"ENTRY8 = True" in z.read("app/__init__.py")
        assert b"DIAGNOSTIC_ONLY = True" in z.read("app/diagnostic_mode.py")
        assert b"OPENVINO_TEST_BUILD = True" in z.read("app/diagnostic_mode.py")
        assert b"/data/faceid8" in z.read("run.sh")
        assert b"curl -fL" not in z.read("Dockerfile")
        assert b"liveness.onnx" not in z.read("Dockerfile")
        assert b"ENTRY8 and" in z.read("app/mqtt_listener.py")
        assert {"entry.py", "independent.py", "addon_runtime.py", "static/index.html"} <= set(z.namelist())
    with pytest.raises(SystemExit):
        build_addon.main(["--commercial", str(tmp_path), str(path)])
