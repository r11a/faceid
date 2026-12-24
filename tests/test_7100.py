"""7.10.0: a switch for two cameras sharing the GPU (7.10.1: on by default); recordings are reviewed only with Frigate."""
import ast
import asyncio
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app.acquisition_diagnostics as diagnostics
from app.engine import FaceEngine
from tests import test_entry_review, test_native_openvino
from tests.test_acquisition_diagnostics import request
from tests.test_setup_693 import addon_config, run_sh_config

ROOT = Path(__file__).parents[1]


class SharedGpuTests(unittest.TestCase):
    def start(self, **options):
        backend, select = test_native_openvino.AutoBackendTests(), FaceEngine._select_native
        def select_f16(engine, devices):
            select(engine, devices)
            engine.native_precision = "f16"     # the stand-in sessions carry no precision
        with patch("app.native_openvino.prepare_overlap", return_value=True) as prepare, \
                patch.object(FaceEngine, "_select_native", select_f16):
            engine, *_ = backend.engine(devices=["GPU.0"], **options)
        return engine, prepare

    def test_switched_off_nothing_is_prepared(self):
        engine, prepare = self.start(gpu_overlap=False)
        self.assertEqual(engine.active_backend, "openvino_gpu")
        prepare.assert_not_called()
        self.assertFalse(engine._lock.report()["overlap"]["enabled"])

    def test_by_default_it_is_checked_and_enabled(self):
        engine, prepare = self.start()
        prepare.assert_called_once()
        self.assertTrue(engine._lock.report()["overlap"]["enabled"])

    def test_it_is_on_until_switched_off(self):
        self.assertIs(run_sh_config({})["openvino_gpu_overlap"], True)
        self.assertIs(run_sh_config({"openvino_gpu_overlap": False})["openvino_gpu_overlap"], False)
        self.assertEqual(addon_config()["schema"]["openvino_gpu_overlap"], "bool?")
        self.assertNotIn("openvino_gpu_overlap", addon_config()["options"])
        call = next(n for n in ast.walk(ast.parse((ROOT / "app/main.py").read_text("utf-8")))
                    if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "FaceEngine")
        value = next(k.value for k in call.keywords if k.arg == "gpu_overlap")
        for config, expected in (({}, True), ({"openvino_gpu_overlap": None}, True), ({"openvino_gpu_overlap": True}, True), ({"openvino_gpu_overlap": False}, False)):
            self.assertIs(eval(compile(ast.Expression(value), "main", "eval"), {"cfg": {"faceid": config}}), expected)


class WithoutFrigateTests(unittest.TestCase):
    def setUp(self):
        self.site = test_entry_review.EntryReviewTests()
        self.site.setUp()
        self.addCleanup(self.site.doCleanups)

    def monitor(self):
        endpoint = next(r.endpoint for r in self.site.app.routes if r.path == "/api/acquisition-diagnostics/monitor")
        with patch.object(diagnostics, "require_pairing_admin", new=AsyncMock(return_value="admin")):
            return json.loads(asyncio.run(endpoint(request(b"", "GET"))).body)

    def test_recordings_are_offered_and_read_only_with_a_frigate_address(self):
        for base, offered in (("http://frigate:5000", True), ("", False)):
            with self.subTest(base=base):
                self.site.frigate.base = base
                self.assertIs(self.monitor()["recordings"], offered)
                self.assertEqual(self.site.client.get(self.site.url, params=self.site.params).status_code,
                                 200 if offered else 503)
        self.assertEqual(self.site.frigate.request.call_count, 1)
