"""Regression tests for the offline runner, without OpenVINO or NNCF in smoke CI."""
import json
from types import SimpleNamespace

import numpy as np
import pytest

from app.decision import DecisionPolicy
from scripts import replay_recognition as replay


def vector(n):
    out = np.zeros(512, np.float32)
    out[n] = 1.
    return out


def options(tmp_path):
    clip = tmp_path / "local.avi"
    clip.write_bytes(b"sample")
    refs = tmp_path / "refs.npz"
    np.savez(refs, p0=vector(0)[None], p1=vector(1)[None])
    return SimpleNamespace(video=clip, calibration=None, references=refs, top_k=1,
                           min_face_px=48, max_frames=10, previous=None)


def face(who, x=20):
    return SimpleNamespace(bbox=np.array([x, 20, x + 100, 120]), det_score=.95,
                           normed_embedding=vector(who))


def test_shared_frames_and_isolated_votes(monkeypatch, tmp_path):
    class Model:
        @staticmethod
        def get(image, face):
            return face.normed_embedding

    args = options(tmp_path)
    original = args.references.read_bytes()
    seen = {"baseline": [], "small": [], "small_int8": []}
    images = [np.full((160, 160, 3), i, np.uint8) for i in range(4)]
    monkeypatch.setattr(replay, "frames", lambda path, limit: ((n, n / 5., im) for n, im in enumerate(images)))
    monkeypatch.setattr(replay, "models", lambda a, d: ({k: k for k in seen}, Model(), {"model_sha256": []}))

    def detect(variant, image):
        seen[variant].append(id(image))
        i = image[0, 0, 0]
        if variant == "small" and i == 1:
            return []
        return [face(1 if variant == "small_int8" else 0)]

    monkeypatch.setattr(replay, "detect", detect)
    report = replay.run(args)
    assert report["mode"] == "offline_shadow_only"
    assert all(v == list(map(id, images)) for v in seen.values())
    assert args.references.read_bytes() == original
    assert {p.name for p in tmp_path.iterdir()} == {"refs.npz", "local.avi"}
    baseline = report["variants"]["baseline"]
    assert baseline["first_confirmation_ms"] == 200.
    assert baseline["frames"][1]["confirmed"] == ["p0"]
    assert report["variants"]["small"]["first_confirmation_ms"] == 600.
    assert report["changed_frames"]["small"]["fewer_usable_faces"] == 1
    assert report["changed_frames"]["small_int8"]["different_confirmed_identities"] == 3
    assert report["changed_frames"]["int8_vs_same_size"]["new_or_changed_confirmation"] == 3

    args.previous = tmp_path / "one.json"
    args.previous.write_text(json.dumps(report), encoding="utf-8")
    rerun = replay.run(args)
    assert all(rerun["changed_frames"]["previous_" + name] == {} for name in seen)
    report["runtime"]["int8"] = {"samples": 2}
    args.previous.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ValueError, match="Calibration sample count"):
        replay.run(args)
    args.video.write_bytes(b"different clip")
    with pytest.raises(ValueError, match="input mismatch"):
        replay.run(args)


def test_replacement_never_confirms_previous_subject(monkeypatch, tmp_path):
    refs = replay.read_references(options(tmp_path).references)
    source = iter([[face(0)], [face(1)], [face(1)]])
    monkeypatch.setattr(replay, "detect", lambda *_: next(source))
    trial = replay.Replay(None, SimpleNamespace(get=lambda *_: None), refs, 48, 1, DecisionPolicy())
    for i in range(3):
        trial.observe(i, i / 8, np.zeros((150, 150, 3), np.uint8))
    assert [s["confirmed"] for s in trial.samples] == [[], [], ["p1"]]


def test_detection_without_references_cannot_claim_identity(monkeypatch):
    monkeypatch.setattr(replay, "detect", lambda *_: [face(0)])
    trial = replay.Replay(None, SimpleNamespace(get=lambda *_: None), {}, 48, 1, DecisionPolicy())
    trial.observe(0, 0, np.zeros((150, 150, 3), np.uint8))
    assert "confirmed" not in trial.samples[0]
    assert trial.report()["first_confirmation_ms"] is None


def test_no_calibration_on_scored_clip_or_playlist(tmp_path):
    args = options(tmp_path)
    args.calibration = tmp_path / "copied.avi"
    args.calibration.write_bytes(args.video.read_bytes())
    with pytest.raises(ValueError, match="independent"):
        replay.run(args)
    args.video.write_bytes(b"#EXTM3U\nhttps://example.invalid/bad\n")
    with pytest.raises(ValueError, match="Expected AVI"):
        next(replay.frames(args.video, 1))
    with pytest.raises(ValueError):
        replay.local_file("rtsp://camera/live")


def test_bad_reference_vectors_rejected(tmp_path):
    path = tmp_path / "bad.npz"
    for entry in ({"p3": np.ones((1, 512))}, {"p0": np.full((1, 512), np.nan)},
                  {"unredacted": vector(1)[None]}, {"p4": np.array([object()])}):
        np.savez(path, **entry)
        with pytest.raises(ValueError):
            replay.read_references(path)


def test_incompatible_timelines_are_not_compared():
    sample = {"index": 0, "at_ms": 0}
    with pytest.raises(ValueError):
        replay.differences([sample], [])
    with pytest.raises(ValueError):
        replay.differences([sample], [{"index": 0, "at_ms": 25}])
