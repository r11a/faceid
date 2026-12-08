"""6.9.8: per-camera restream choice, resources view, dial preference and native detector test."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from app import resources
from app import setup_wizard as setup
from app.camera_profiles import CameraProfiles
from app.frigate_api import FrigateAPI
from tests.test_setup_startup import UpgradeParityTests, start
from tests.test_setup_wizard import frigate_config


def config_with_sub():
    config = frigate_config()
    config["go2rtc"]["streams"].update({"Enterance_sub": ["rtsp://cam/sub"], "Enterance2": ["rtsp://other"]})
    return config


class RestreamChoiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)

    def test_candidates_list_the_cameras_restreams_only(self):
        config = config_with_sub()
        streams = config["go2rtc"]["streams"]
        self.assertEqual(setup.stream_candidates("Enterance", config["cameras"]["Enterance"], streams),
                         [{"alias": "Enterance", "label": "Enterance"}, {"alias": "Enterance_sub", "label": "Enterance_sub"}])
        self.assertEqual(setup.stream_candidates("Garden", config["cameras"]["Garden"], streams),
                         [{"alias": "Garden_sub", "label": "Sub"}])
        cameras = {c["camera"]: c for c in setup.frigate_cameras(config, overrides={"Enterance": "Enterance_sub"})}
        self.assertEqual((cameras["Enterance"]["restream"], cameras["Enterance"]["default_restream"]),
                         ("Enterance_sub", "Enterance"))
        self.assertNotIn("rtsp", json.dumps(cameras))

    def test_reader_uses_the_chosen_restream_and_falls_back_when_it_disappears(self):
        config = config_with_sub()
        api = FrigateAPI("http://frigate.local:5000")
        response = SimpleNamespace(status_code=200, json=lambda: config, close=lambda: None)
        with patch.object(api, "request", return_value=response):
            self.assertEqual(api.live_url("Enterance"), "rtsp://frigate.local:8554/Enterance")
            api.restream_overrides = {"Enterance": "Enterance_sub"}
            self.assertEqual(api.live_url("Enterance"), "rtsp://frigate.local:8554/Enterance_sub")
            self.assertEqual(api.restream_url("Enterance_sub"), "rtsp://frigate.local:8554/Enterance_sub")
            self.assertIsNone(api.restream_url("../etc"))
            api.restream_overrides = {"Enterance": "Gone_sub"}
            self.assertEqual(api.live_url("Enterance"), "rtsp://frigate.local:8554/Enterance")

    def test_apply_sets_and_clears_the_choice_and_a_studio_save_keeps_it(self):
        profiles = CameraProfiles(self.data / "camera_profiles.json")
        profiles.update("Enterance", min_face_px=48, role="entry")
        setup.SetupState(self.data).initialize(True)
        setup.apply_setup(self.data, profiles, {"cameras": {"Enterance": {"gpu_decode": True, "decode_width": 0, "decode_step": 2}},
                                                "streams": {"Enterance": "Enterance_sub"}})
        self.assertEqual(profiles.restream_map(), {"Enterance": "Enterance_sub"})
        profiles.update("Enterance", min_face_px=40, role="entry")
        self.assertEqual(profiles.get("Enterance")["restream_alias"], "Enterance_sub")
        setup.apply_setup(self.data, profiles, {"streams": {"Enterance": None}})
        self.assertEqual(profiles.restream_map(), {})
        self.assertEqual(profiles.get("Enterance")["decode"]["decode_step"], 2)
        for bad in ({"streams": {"Enterance": "../x"}}, {"streams": ["Enterance"]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                setup.apply_setup(self.data, profiles, bad)

    def test_geometry_change_is_detected_when_the_stream_is_switched(self):
        store = setup.SetupState(self.data)
        store.initialize(False)
        profiles = CameraProfiles(self.data / "camera_profiles.json")
        frigate = SimpleNamespace(config=config_with_sub, live_url=lambda c: "rtsp://x", restream_overrides={})
        monitor = setup.GeometryMonitor(self.data, store, frigate, profiles, enabled=lambda c: c == "Enterance",
                                        probe=lambda url: {"ok": False})
        monitor.accept("Enterance")
        frigate.restream_overrides = {"Enterance": "Enterance_sub"}
        monitor.check()
        self.assertIn("restream", setup.camera_status(store.read(), "Enterance")["changes"][0]["field"])

    def test_effective_configuration_is_unchanged_without_a_choice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = UpgradeParityTests.make_687_install(None, root)
            first, _, _, _ = start(root)
            self.assertNotIn("restream", first["cameras"]["Enterance"])
            setup.apply_setup(data, CameraProfiles(data / "camera_profiles.json"), {"streams": {"Enterance": "Enterance_sub"}})
            chosen, _, _, _ = start(root)
            self.assertEqual(chosen["cameras"]["Enterance"]["restream"], "Enterance_sub")
            setup.rollback(data)
            restored, _, _, _ = start(root)
            self.assertEqual(first, restored)


class UsageTests(unittest.TestCase):
    def test_engine_time_is_counted_per_camera_once(self):
        engine = SimpleNamespace()
        engine.detect_faces = lambda image: time.sleep(0.01) or []
        engine.faces = lambda image, recognize=True: engine.detect_faces(image)
        resources.instrument(engine, ("faces", "detect_faces"))
        resources.instrument(engine, ("faces", "detect_faces"))  # idempotent
        before = resources.USAGE.totals()
        with resources.camera_tag("door-698"):
            engine.faces(None)
        resources.tagged("yard-698", engine.detect_faces)(None)
        ms, calls = resources.USAGE.totals()
        self.assertEqual(calls["door-698"] - before[1].get("door-698", 0), 1)  # nested call counted once
        self.assertGreater(ms["door-698"] - before[0].get("door-698", 0), 0)
        self.assertEqual(calls["yard-698"], 1)

    def test_preferences_default_on_and_validate(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(resources.read_preferences(tmp), {"resource_dial": True})
            self.assertEqual(resources.write_preferences(tmp, {"resource_dial": False}), {"resource_dial": False})
            self.assertEqual(resources.read_preferences(tmp), {"resource_dial": False})
            for bad in ({"resource_dial": "no"}, {"other": True}, {}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    resources.write_preferences(tmp, bad)

    def test_gpu_counters_are_read_once_per_drm_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            fdinfo = Path(tmp) / "42" / "fdinfo"
            fdinfo.mkdir(parents=True)
            client = "drm-driver:\ti915\ndrm-client-id:\t7\ndrm-engine-video:\t5000 ns\ndrm-engine-render:\t100 ns\ndrm-engine-capacity-video:\t2\n"
            (fdinfo / "5").write_text(client)
            (fdinfo / "6").write_text(client)          # same client through a second descriptor
            (fdinfo / "1").write_text("pos:\t0\nflags:\t02\n")
            with patch.object(resources, "_PROC", Path(tmp)):
                self.assertEqual(resources._gpu_busy_ns(42), {"busy": {"video": 5000, "render": 100},
                                                              "capacity": {"video": 2}})
                self.assertIsNone(resources._gpu_busy_ns(43))

    def test_report_attributes_decode_gpu_and_recognition_per_camera(self):
        reader = SimpleNamespace(report=lambda: {"state": "streaming", "width": 1280, "height": 720}, frames=0)
        item = {"reader": reader, "consumers": {"page": True}, "thread": "fidr1", "pid": 99, "decoder": "gpu"}
        sample = lambda t, jiffies, child, video, frames, ms: {
            "t": t, "system": (100, 1000), "process": jiffies, "threads": {"fidr1": jiffies // 2},
            "children": {99: child}, "child_gpu": {99: {"busy": {"video": video}, "capacity": {}}},
            "process_gpu": None, "rc6": None, "frames": {id(reader): frames},
            "usage": {"door": ms}, "readers": {"door": {id(reader): item}}}
        processor = SimpleNamespace(camera_profiles=None, frigate=None, camera_enabled=lambda c: True)
        monitor = resources.ResourceMonitor(processor)
        with patch.object(resources, "_ticks", return_value=100):
            report = monitor._report(sample(0, 0, 0, 0, 0, 0), sample(2, 100, 40, int(0.5e9), 16, 400))
        door = report["cameras"][0]
        self.assertEqual((door["camera"], door["fps"], door["decode_cpu_pct"]), ("door", 8.0, 45.0))  # thread 25% + ffmpeg 20%
        self.assertEqual(door["gpu"], {"video": 25.0})
        self.assertEqual(door["recognition_ms_per_s"], 200.0)
        # 6.9.9: engine time is its own number (% of one engine), never added to CPU.
        self.assertEqual((door["engine_pct"], door["share_pct"]), (20.0, 100.0))
        self.assertNotIn("load_pct", door)
        self.assertEqual(report["faceid_cpu_pct"], 70.0)


    def test_native_and_shadow_readers_are_measured_once_per_process(self):
        def reader(pid, thread, device=None):
            capture = SimpleNamespace(process=SimpleNamespace(pid=pid), device=device, frames=1)
            return SimpleNamespace(_capture=capture, os_thread_name=thread, frames=0,
                                   report=lambda: {"state": "streaming"})

        def pool(readers):
            return SimpleNamespace(lock=threading.Lock(), readers=readers, regular_sources={},
                                   calibration_sources={}, observation_sources=readers, lingering={})

        frigate = pool({"door": reader(21, "fid1", "/dev/dri/card0")})
        native = pool({"door": reader(22, "fid2"), "gate": reader(23, "fid3")})
        monitor = resources.ResourceMonitor(SimpleNamespace(
            frigate=SimpleNamespace(live_frames=frigate),
            stream_observations=SimpleNamespace(native=SimpleNamespace(pool=native))))
        hardware = frigate.readers["door"]._capture
        hardware.frames = 0
        door = monitor._readers()["door"][id(frigate.readers["door"])]
        self.assertIsNone(door["decoder"])
        hardware.frames = 1
        ticks = {21: 0, 22: 0, 23: 0}
        threads = {"fid1": 0, "fid2": 0, "fid3": 0}
        def jiffies(path):
            return 0 if path.parent.name == "self" else ticks[int(path.parent.name)]
        def gpu(pid):
            return {"busy": {"video": ticks[pid] * 10000000}, "capacity": {}} if pid == 21 else None
        with patch.object(resources, "_stat_jiffies", side_effect=jiffies), \
             patch.object(resources, "_threads", side_effect=lambda: dict(threads)), \
             patch.object(resources, "_gpu_busy_ns", side_effect=gpu), \
             patch.object(resources, "_ticks", return_value=100):
            before = monitor._sample()
            ticks.update({21: 10, 22: 20, 23: 30})
            threads.update({"fid1": 2, "fid2": 3, "fid3": 4})
            native.readers["door"].frames = 5
            frigate.readers["door"].frames = 6
            after = monitor._sample()
            after["t"] = before["t"] + 1
            report = monitor._report(before, after)
        cameras = {item["camera"]: item for item in report["cameras"]}
        self.assertEqual({name for name, camera in cameras.items() if camera["active"]}, {"door", "gate"})
        self.assertEqual(report["faceid_cpu_pct"], 60)
        self.assertEqual(cameras["door"]["decode_cpu_pct"], 35)
        self.assertEqual(cameras["door"]["gpu"], {"video": 10})
        self.assertEqual(cameras["door"]["fps"], 11)
        self.assertEqual(cameras["door"]["decoder"], "mixed")
        self.assertEqual(cameras["door"]["reader_count"], 2)
        self.assertTrue(cameras["door"]["consumers"]["native"])
        self.assertTrue(cameras["door"]["consumers"]["event"])
        self.assertEqual(cameras["gate"]["decode_cpu_pct"], 34)
        self.assertEqual(cameras["gate"]["decoder"], "cpu")


class FakeReader:
    def __init__(self):
        self.sequence = 0

    def frame_record(self):
        self.sequence += 1
        return {"sequence": self.sequence, "arrived": time.monotonic(), "image": np.zeros((4, 4, 3), np.uint8)}


class FakeEngine:
    active_backend = "cpu"

    def __init__(self):
        self.detect_calls = 0
        self.lock = threading.RLock()

    def background_work(self, timeout=None):
        return self.lock

    def detect_faces(self, image):
        self.detect_calls += 1
        return [SimpleNamespace(det_score=0.9, bbox=(10, 10, 90, 100))]

    def faces(self, image, recognize=True):
        raise AssertionError("the native detector test never recognizes")

    def live_activity(self):
        return {"active": False}


class NativeDetectorTestTests(unittest.TestCase):
    def make(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reader = FakeReader()
        pool = SimpleNamespace(observation_sources={}, acquire_calibration=lambda camera, url: reader)
        frigate = SimpleNamespace(live_url=lambda camera: "rtsp://f:8554/door" if camera == "door" else None,
                                  live_frames=pool)
        self.engine = FakeEngine()
        test = resources.NativeDetectorTest(SimpleNamespace(frigate=frigate), self.engine, Path(tmp.name))
        return test, pool

    def test_validates_and_refuses_cameras_without_a_restream(self):
        test, _ = self.make()
        for args in (("door", 3, 5), ("door", 4, 0), ("door", 4, 2000), ("yard", 4, 5)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                test.start(*args)

    def test_measures_faces_matches_frigate_and_pauses_for_person_events(self):
        test, pool = self.make()
        test.start("door", 8, 5)
        self.assertRaises(RuntimeError, test.start, "door", 8, 5)
        deadline = time.monotonic() + 3
        while test.status()["summary"]["frames"] < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        test.note_frigate_event({"id": "e1", "camera": "door", "label": "person", "start_time": time.time()}, "new", False)
        test.note_frigate_event({"id": "e2", "camera": "yard", "label": "person", "start_time": time.time()}, "new", False)
        pool.observation_sources["door"] = "rtsp://f:8554/door"   # a person event takes the stream
        frames = test.status()["summary"]["frames"]
        time.sleep(0.4)
        self.assertLessEqual(test.status()["summary"]["frames"] - frames, 1)
        status = test.stop()
        summary = status["summary"]
        self.assertFalse(status["running"])
        self.assertEqual((summary["frigate_events"], summary["matched"]), (1, 1))
        self.assertGreater(summary["paused_seconds"], 0)
        lines = [json.loads(line) for line in test.log_file().read_text().splitlines()]
        self.assertEqual([lines[0]["type"], lines[-1]["type"]], ["start", "end"])
        self.assertIn("face", {line["type"] for line in lines})
        self.assertIn("frigate", {line["type"] for line in lines})


if __name__ == "__main__":
    unittest.main()
