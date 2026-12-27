import hashlib
import unittest
from pathlib import Path

import yaml

from app import VERSION


ROOT = Path(__file__).parents[1]


class ReleaseManifestTests(unittest.TestCase):
    def test_door_source_is_complete_and_separate_from_legacy_installs(self):
        addon = ROOT / "faceid-addon"
        config = yaml.safe_load((addon / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual((config["slug"], config["arch"], config["boot"]), ("faceid_door8", ["amd64"], "manual"))
        self.assertFalse(config["options"]["access1_enabled"])
        init = (addon / "app/__init__.py").read_text()
        for line in ('ENTRY8 = True', 'ENTRY8_DOOR = True', f'VERSION = "{VERSION}"'):
            self.assertIn(line, init.splitlines())
        for module in ("entry", "addon_runtime", "independent", "candidate", "intel_identity", "gallery_audit"):
            source = ROOT / "scripts/entry_shadow" / (module + ".py")
            self.assertEqual(source.read_text(encoding="utf8"), (addon / source.name).read_text(encoding="utf8"))
        manifest = (addon / "licenses/manifest.sha256").read_text()
        models = set()
        for line in manifest.splitlines():
            digest, name = line.split("  ")
            if name.startswith("models/"):
                models.add(Path(name).name)
            else:
                data = (addon / name).read_bytes().replace(b"\r\n", b"\n")
                self.assertEqual(hashlib.sha256(data).hexdigest(), digest, name)
        self.assertEqual(models, {"met-medium.onnx", "point.bin", "point.xml", "retail.bin", "retail.xml", "liveness.onnx"})
        self.assertIn("sha256sum -c licenses/manifest.sha256", (addon / "Dockerfile").read_text())

    def test_versioned_ingress_entry_has_no_leading_slash(self):
        manifest = yaml.safe_load(
            (ROOT / "faceid-addon" / "config.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["version"], VERSION)
        self.assertEqual(manifest["ingress_entry"], f"ui-{VERSION}")
        self.assertFalse(manifest["ingress_entry"].startswith("/"))


if __name__ == "__main__":
    unittest.main()
