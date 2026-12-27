"""Identity adapter checks without a model download or a camera."""

import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
from intel_identity import EXPECTED, TARGET, IntelIdentity, align


class IdentityTest(unittest.TestCase):
    def setUp(self):
        self.frame = np.random.default_rng(8).integers(0, 256, (180, 165, 3), dtype=np.uint8)
        self.face = SimpleNamespace(kps=TARGET + (11, 27))
        self.identity = IntelIdentity.__new__(IntelIdentity)
        self.session = self.identity.session = MagicMock(inputs=[SimpleNamespace(name="0")])
        self.session.run.return_value = [np.ones((1, 256, 1, 1), np.float32)]

    def test_alignment_and_pixels_have_the_measured_bgr_layout(self):
        crop = self.frame[27:155, 11:139]
        np.testing.assert_array_equal(align(self.frame, self.face.kps), crop)
        value = self.identity.get(self.frame, self.face)
        self.assertIs(value, self.face.embedding)
        self.assertEqual(value.dtype, np.float32)
        np.testing.assert_array_equal(value, np.full(256, 1 / 16))
        blob = self.session.run.call_args.args[1]["0"]
        self.assertEqual(blob.dtype, np.float32)
        np.testing.assert_array_equal(blob, crop.transpose(2, 0, 1)[None])

    def test_invalid_points_cannot_create_an_embedding(self):
        for points in (
            None,
            TARGET[:4],
            np.zeros((5, 2)),
            np.arange(10).reshape(5, 2),
            TARGET * [-1, 1],
            np.full((5, 2), np.nan),
            np.full((5, 2), np.inf),
        ):
            with self.subTest(points=points):
                face = SimpleNamespace(kps=points)
                self.assertIsNone(self.identity.signature(self.frame, face))
                with self.assertRaises(ValueError):
                    self.identity.get(self.frame, face)
                self.assertFalse(hasattr(face, "embedding"))
        self.session.run.assert_not_called()

    def test_incorrect_image_format_is_rejected(self):
        for frame in (self.frame[:, :, 0], self.frame[:0], self.frame.astype(np.float32)):
            with self.assertRaises(ValueError):
                self.identity.get(frame, self.face)
        self.session.run.assert_not_called()

    def test_output_is_validated_before_publishing(self):
        for result in (
            np.ones((1, 512)),
            np.ones((1, 256)),
            *(np.full((1, 256, 1, 1), value, np.float32) for value in (0, np.nan, np.inf)),
        ):
            self.session.run.return_value = [result]
            with self.assertRaises(ValueError):
                self.identity.get(self.frame, self.face)
            self.assertFalse(hasattr(self.face, "embedding"))

    def test_both_files_are_checked_before_compilation(self):
        with tempfile.TemporaryDirectory() as tmp, patch("intel_identity.NativeSession") as session:
            directory = Path(tmp)
            fake = {name: hashlib.sha256(name.encode()).hexdigest() for name in EXPECTED}
            with patch.dict(EXPECTED, fake):
                for name in fake:
                    path = directory / name
                    with self.assertRaisesRegex(ValueError, name):
                        IntelIdentity(MagicMock(), directory)
                    path.write_bytes(b"corrupt")
                    with self.assertRaisesRegex(ValueError, name):
                        IntelIdentity(MagicMock(), directory)
                    path.write_bytes(name.encode())
            session.assert_not_called()

    def test_explicit_devices_and_gpu_capability(self):
        core = MagicMock()
        with patch("intel_identity.EXPECTED", {}), patch("intel_identity.NativeSession") as factory:
            core.get_property.return_value = ["FP32"]
            with self.assertRaises(RuntimeError):
                IntelIdentity(core, ".", "GPU")
            with self.assertRaises(ValueError):
                IntelIdentity(core, ".", "AUTO")
            factory.assert_not_called()
            core.get_property.return_value = ["FP16"]
            factory.return_value = self.session
            self.session.static_shape = (1, 3, 128, 128)
            for device, precision in (("GPU.0", "f16"), ("CPU", "f32")):
                identity = IntelIdentity(core, ".", device)
                self.assertIs(identity.session, self.session)
                args = factory.call_args.args
                self.assertEqual(args[2:4], (device, self.session.static_shape))
                self.assertEqual(args[4]["INFERENCE_PRECISION_HINT"], precision)
                self.assertEqual(args[4]["NUM_STREAMS"], "1")


if __name__ == "__main__":
    unittest.main()
