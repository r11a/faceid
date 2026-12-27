import hashlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import model_pack


class ModelPackTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.source = Path(temp)
        self.destination = self.source / "models.zip"
        expected = {}
        for name in ("met-medium.onnx", "point.bin", "point.xml", "retail.bin", "retail.xml"):
            data = name.encode()
            (self.source / name).write_bytes(data)
            expected[name] = hashlib.sha256(data).hexdigest()
        self.expected = expected
        self.enterContext(patch.object(model_pack, "DETECTOR", expected))
        self.enterContext(patch.object(model_pack, "IDENTITY", {}))
        self.enterContext(patch.object(model_pack, "HERE", self.source))
        for name in ("Apache-2.0.txt", "NOTICE"):
            (self.source / name).write_bytes((Path(__file__).parent / name).read_bytes())
        (self.source / "MODEL_NOTICES.md").write_text("\n".join(expected.values()))

    def test_unrelated_weights_and_biometric_data_are_excluded(self):
        for name in ("w600k_r50.onnx", "det_10g.onnx", "liveness.onnx", "embeddings.npy", "face.jpg"):
            (self.source / name).write_bytes(b"excluded")
        model_pack.build(self.source, self.destination)
        with zipfile.ZipFile(self.destination) as z:
            self.assertEqual(set(z.namelist()), set(self.expected) | {
                "Apache-2.0.txt", "NOTICE", "MODEL_NOTICES.md", "manifest.sha256"
            })
            self.assertIn(b"Metrika Labs", z.read("NOTICE"))
        with self.assertRaises(FileExistsError):
            model_pack.build(self.source, self.destination)

    def test_changed_files_do_not_create_a_partial_archive(self):
        for name in ("retail.bin", "Apache-2.0.txt", "MODEL_NOTICES.md", "NOTICE"):
            file = self.source / name
            saved = file.read_bytes()
            file.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                model_pack.build(self.source, self.destination)
            self.assertFalse(self.destination.exists())
            file.write_bytes(saved)

    def test_unreviewed_inventory_rejected(self):
        self.expected["another.onnx"] = "bad"
        with self.assertRaises(ValueError):
            model_pack.build(self.source, self.destination)

    def test_valid_trial_still_reports_commercial_hold(self):
        model_pack.build(self.source, self.destination)
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            model_pack.main(["--verify", str(self.destination)])
        self.assertIn("integrity verified", output.getvalue())
        self.assertIn("Commercial HA release BLOCKED", output.getvalue())

    def test_missing_extra_duplicate_and_linked_members_are_rejected(self):
        model_pack.build(self.source, self.destination)
        with zipfile.ZipFile(self.destination) as z:
            items = [(n, z.read(n)) for n in z.namelist()]
        for case in ("missing", "extra", "duplicate", "symlink"):
            with self.subTest(case=case):
                out = self.source / f"{case}.zip"
                with zipfile.ZipFile(out, "w") as z:
                    for name, data in items:
                        if name == "NOTICE" and case == "missing":
                            continue
                        if name == "NOTICE" and case == "symlink":
                            name = zipfile.ZipInfo(name)
                            name.external_attr = 0o120777 << 16
                        z.writestr(name, data)
                    if case == "extra":
                        z.writestr("liveness.onnx", b"excluded")
                    if case == "duplicate":
                        with self.assertWarns(UserWarning):
                            z.writestr(*items[0])
                with self.assertRaises(ValueError):
                    model_pack.verify(out)

    def test_manifest_cannot_authorize_changed_models_or_notices(self):
        model_pack.build(self.source, self.destination)
        with zipfile.ZipFile(self.destination) as z:
            files = {n: z.read(n) for n in z.namelist()}
        for name in ("retail.bin", "NOTICE", "MODEL_NOTICES.md", "Apache-2.0.txt", "manifest.sha256"):
            with self.subTest(name=name):
                altered = {**files, name: files[name] + b"modified"}
                if name != "manifest.sha256":
                    altered["manifest.sha256"] = "".join(
                        f"{hashlib.sha256(b).hexdigest()}  {n}\n"
                        for n, b in altered.items() if n != "manifest.sha256"
                    ).encode()
                out = self.source / "changed.zip"
                with zipfile.ZipFile(out, "w") as z:
                    for key, value in altered.items():
                        z.writestr(key, value)
                with self.assertRaises(ValueError):
                    model_pack.verify(out)
