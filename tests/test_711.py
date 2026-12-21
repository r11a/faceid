"""7.1.1: hardware support and diagnostics from 7.0.2.

Ported tests also live in test_claude_stream_pipeline (render node, per-stream GPU failures,
stuck pipe reads), test_resources_698 (both reader pools), test_capture_association_connector
(rejection counts) and test_clip_frames (one forward pass).
"""
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import hardware, live_frames
from app.camera_profiles import CameraProfiles
from app.engine import _model_sha256
from app.keep_open import KeepOpen
from app.native_source import NativeSource
import test_6120

URL = "rtsp://user:secret@10.0.0.160:554/stream1"


class CpuBudgetTests(unittest.TestCase):
    """From 7.0.2's test_cpu_budget (pytest), in our unittest style."""

    def configure(self, tmp, group, fstype, root="/"):
        mount = tmp / "mount"
        mount.mkdir()
        proc = tmp / "proc"
        proc.mkdir()
        (proc / "cgroup").write_text(group)
        (proc / "mountinfo").write_text(
            f"20 1 0:23 {root} {mount.as_posix()} rw - {fstype} cgroup rw,cpu,cpuacct\n")
        for patcher in (patch.object(hardware, "_PROC_SELF", proc),
                        patch.object(hardware, "_DEFAULT_MOUNT", tmp / "unmounted"),
                        patch.object(hardware.os, "cpu_count", lambda: 24),
                        patch.object(hardware.os, "sched_getaffinity", lambda pid: set(range(12)), create=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return mount

    def test_v2_uses_lowest_visible_ancestor_quota(self):
        with tempfile.TemporaryDirectory() as temp:
            mount = self.configure(Path(temp), "0::/tenant/service/work\n", "cgroup2", "/tenant")
            leaf = mount / "service" / "work"
            leaf.mkdir(parents=True)
            (mount / "cpu.max").write_text("900000 100000")
            (leaf.parent / "cpu.max").write_text("350000 100000")
            (leaf / "cpu.max").write_text("max 100000")
            self.assertEqual(hardware.cpu_budget(), 3)

    def test_v1_namespace_root_and_fractional_quota(self):
        with tempfile.TemporaryDirectory() as temp:
            mount = self.configure(Path(temp), "3:cpuacct,cpu:/\n", "cgroup", "/docker/abcdef")
            (mount / "cpu.cfs_period_us").write_text("100000")
            (mount / "cpu.cfs_quota_us").write_text("25000")
            self.assertEqual(hardware.cpu_budget(), 1)
            (mount / "cpu.cfs_quota_us").write_text("-1")
            self.assertEqual(hardware.cpu_budget(), 12)

    def test_automatic_threads_reserve_capacity(self):
        # The N100 (4 CPUs) keeps the 6.12.0 value of 2.
        for budget, threads in ((1, 1), (3, 1), (4, 2), (16, 8), (128, 8)):
            with self.subTest(budget=budget):
                self.assertEqual(hardware.auto_cpu_threads(budget), threads)


class DeviceDiscoveryTests(unittest.TestCase):
    """Auto device order, with the 6.12.0 engine fakes (OpenVINO answers as given)."""

    def setUp(self):
        self.fixture = test_6120.EngineTests()
        self.fixture.setUp()
        self.fixture.working = {"GPU", "CPU"}

    @property
    def calls(self):
        return self.fixture.calls

    def _engine_override(self, devices, error, **kwargs):
        fixture = self.fixture
        detection = SimpleNamespace(model_file="det_10g.onnx", session=test_6120.OnnxSession("det_10g.onnx"),
                                    static_shape_sessions=True)
        recognition = SimpleNamespace(model_file="w600k_r50.onnx", session=test_6120.OnnxSession("w600k_r50.onnx"),
                                      input_size=(112, 112))
        analysis = SimpleNamespace(prepare=lambda **kw: None, get=lambda image: [], det_model=detection,
                                   models={"detection": detection, "recognition": recognition})
        ort = fixture.onnxruntime(("CPUExecutionProvider",))
        with patch.dict(sys.modules, {"insightface.app": SimpleNamespace(FaceAnalysis=Mock(return_value=analysis)),
                                      "onnxruntime": ort}), \
                patch("app.native_openvino.available", return_value=True), \
                patch("app.native_openvino.discover_devices", return_value=(devices, error)), \
                patch("app.hardware.cpu_budget", return_value=4), \
                patch("app.native_openvino.prepare_sessions", side_effect=fixture.prepare):
            return test_6120.FaceEngine(**kwargs)

    def test_n100_order_is_unchanged(self):
        engine = self._engine_override(["CPU", "GPU"], None)
        self.assertEqual(self.calls, [("GPU", 2, "f16")])
        self.assertIsNone(engine.health()["hardware"]["fallback_reason"])
        self.assertEqual(engine.health()["hardware"]["openvino_devices"], ["CPU", "GPU"])

    def test_every_gpu_is_tried_before_the_cpu(self):
        self.fixture.working = {"GPU.1", "CPU"}
        engine = self._engine_override(["CPU", "GPU.0", "GPU.1"], None)
        self.assertEqual([call[0] for call in self.calls], ["GPU.0", "GPU.1"])
        self.assertEqual(engine.health()["hardware"]["fallback_reason"], "openvino_gpu_setup_failed")

    def test_no_gpu_goes_straight_to_the_cpu_and_says_why(self):
        engine = self._engine_override(["CPU"], None)
        self.assertEqual(self.calls, [("CPU", 2, "f16")])
        self.assertEqual(engine.health()["hardware"]["fallback_reason"], "openvino_gpu_unavailable")

    def test_explicit_threads_win(self):
        self.fixture.working = {"CPU"}
        self._engine_override(["CPU", "GPU"], None, cpu_threads=3)
        self.assertEqual(self.calls[-1], ("CPU", 3, "f16"))


class DriftLimitTests(unittest.TestCase):
    """Codex's simulation: stream time 120 ms per frame, reads blocking for each frame."""

    def run_drift(self, wall_step, frames):
        reader = live_frames.LiveFrameReader("rtsp://fixture/front")
        reader.strict_lag = False
        accepted = None
        for n in range(1, frames + 1):
            reader.note_read(wall_step)
            accepted = reader.accept_position(n * 120, 100 + n * wall_step, 100)
        return reader, accepted

    def test_camera_clock_drift_like_enterance_is_followed(self):
        # 121.5 ms of wall time per 120 ms of stream: about 12 ms/s, as Enterance measures.
        reader, accepted = self.run_drift(0.1215, 550)
        self.assertTrue(accepted)
        self.assertLess(reader.lag_ms, 750)
        self.assertTrue(8 <= reader.drift_rate <= 14, reader.drift_rate)
        self.assertIn("drift_ms_per_s", reader.read_stats())

    def test_fast_growth_is_treated_as_real_delay(self):
        # 126 ms per 120 ms (about 48 ms/s): followed only up to 25 ms/s, so it is rejected.
        reader, accepted = self.run_drift(0.126, 500)
        self.assertFalse(accepted)
        self.assertEqual(reader.clock_reason, "buffering_growth")


class KeepOpenTests(unittest.TestCase):
    def test_keep_open_skips_wakeup_cameras(self):
        with tempfile.TemporaryDirectory() as temp:
            store = CameraProfiles(Path(temp) / "profiles.json")
            store.add_direct_camera("native", URL)
            store.update("shadow", min_face_px=40, role="entry", observation_source="frigate_restream",
                         trust_local_video_network=True)
            store.set_wakeup("shadow", native_shadow=True)
            for camera in ("native", "shadow"):
                store.set_keep_open(camera, True)
            processor = SimpleNamespace(camera_profiles=store, camera_enabled=lambda _: True,
                                        frigate=SimpleNamespace(_live_url=lambda _: URL))
            self.assertEqual(KeepOpen(processor).sources(), {"shadow": URL})
            self.assertIn("native", NativeSource(Mock(), processor).wanted())


class DiagnosticsTests(unittest.TestCase):
    def test_model_checksum(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "model.onnx"
            path.write_bytes(b"weights")
            self.assertEqual(_model_sha256(path), hashlib.sha256(b"weights").hexdigest())
            self.assertIsNone(_model_sha256(Path(temp) / "missing.onnx"))


if __name__ == "__main__":
    unittest.main()
