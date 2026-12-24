"""7.10.1: FaceID recovers by itself from a dead camera thread, a stuck model call and a device fault;
history is cleaned every day and the logs are bounded."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import backup_util, engine_watch, live_frames, native_source
from app.engine import CALL_LIMIT, DEVICE_CHANGE_LIMIT, PICTURE_LIMIT, FaceEngine, InferenceLock
from app.engine_watch import EngineWatch
from app.runtime_health import RuntimeHealth
from tests.test_native_openvino import AutoBackendTests

ROOT = Path(__file__).parents[1]
URL = "rtsp://10.0.0.1/1"
AROUND = SimpleNamespace(session=SimpleNamespace(on_failure=None))


def wait_for(condition, seconds=5):
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            raise AssertionError("did not happen in time")
        time.sleep(.01)


def dead_thread():
    thread = threading.Thread(target=lambda: None)
    thread.start()
    thread.join()
    return thread


class CameraTests(unittest.TestCase):
    def test_an_unexpected_decoder_error_reopens_the_stream(self):
        opened = []
        def capture(url, decode):
            opened.append(url)
            return SimpleNamespace(isOpened=lambda: True, read=Mock(side_effect=RuntimeError("private url")),
                                   release=lambda: None, frames=0)
        reader = live_frames.LiveFrameReader(URL, capture_factory=capture)
        with self.assertLogs(live_frames._LOGGER, "WARNING") as logs:
            reader.start()
            self.addCleanup(reader.stop)
            wait_for(lambda: len(opened) >= 2)
        self.assertTrue(reader.thread.is_alive())
        self.assertNotIn("private url", " ".join(logs.output))

    def test_the_pool_replaces_a_dead_reader_and_keeps_a_living_one(self):
        with patch.object(live_frames.LiveFrameReader, "run", lambda reader: reader.stopped.wait()):
            pool = live_frames.LiveFramePool()
            self.addCleanup(pool.close)
            first = pool.acquire_observation("door", URL)
            self.assertIs(pool.acquire_observation("door", URL), first)
            first.thread = dead_thread()
            second = pool.acquire_observation("door", URL)
            self.assertIsNot(second, first)
            self.assertTrue(second.thread.is_alive())

    def source(self):
        self.pool = SimpleNamespace(acquire_observation=Mock(), release_observation=Mock())
        source = native_source.NativeSource(Mock(), SimpleNamespace(), pool=self.pool)
        source.running.set()
        return source, {"door": (URL, {"event_source": "native", "enabled": True})}

    def test_the_regular_check_restarts_a_dead_camera_and_leaves_a_living_one(self):
        source, wanted = self.source()
        with patch.object(native_source.Watcher, "run", lambda watcher: watcher.stop_event.wait()):
            source._sync_watchers(wanted)
            first = source.watchers["door"]
            source._sync_watchers(wanted)
            self.assertIs(source.watchers["door"], first)
            for break_it in (lambda w: setattr(w, "thread", dead_thread()),
                             lambda w: setattr(w, "reader", SimpleNamespace(thread=dead_thread()))):
                old = source.watchers["door"]
                break_it(old)
                source.claims["door"] = {"dana": "event-1"}
                with self.assertLogs(native_source.log, "ERROR"):
                    source._sync_watchers(wanted)
                new = source.watchers["door"]
                self.assertIsNot(new, old)
                self.assertTrue(new.thread.is_alive() and old.stop_event.is_set())
                self.assertEqual(source.claims["door"], {"dana": "event-1"})    # nobody is asked for twice
            new.stop_event.set()
        self.assertEqual(self.pool.release_observation.call_count, 2)
        self.assertLessEqual(native_source.SYNC_SECONDS, 5)


class StuckCallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.calls = []
        self.engine = SimpleNamespace(running_calls=lambda: list(self.calls), return_due=lambda: False)
        self.restart = Mock()
        self.watch = EngineWatch(self.engine, self.data, idle=lambda: True, restart=self.restart)

    def looks(self, count):
        for _ in range(count):
            self.watch.check()

    def test_a_stuck_call_restarts_and_says_so(self):
        self.calls = [(("detect@door", 1.0), CALL_LIMIT)]
        self.looks(CALL_LIMIT - 1)
        self.restart.assert_not_called()
        with self.assertLogs("faceid.engine", "CRITICAL"), patch("faulthandler.dump_traceback") as dump:
            self.looks(1)
        self.restart.assert_called_once_with()
        dump.assert_called_once()
        processor = SimpleNamespace(queue=Mock(qsize=lambda: 0), events={}, audit=None)
        report = RuntimeHealth(self.data, processor).report()
        self.assertAlmostEqual(report["checks"]["self_restart"], time.time(), delta=5)
        self.assertTrue(any("restarted itself" in line for line in report["warnings"]))

    def test_a_reason_that_cannot_be_saved_does_not_prevent_the_restart(self):
        self.watch.data_dir = self.data / "missing"
        self.calls = [(("detect@door", 1.0), 1)]
        with self.assertLogs("faceid.engine"), patch("faulthandler.dump_traceback"):
            self.looks(1)
        self.restart.assert_called_once_with()

    def test_many_short_calls_are_not_one_stuck_call(self):
        for start in range(CALL_LIMIT * 4):
            self.calls = [(("detect@door", float(start)), CALL_LIMIT)]
            self.looks(1)
        self.restart.assert_not_called()

    def test_an_old_or_broken_note_is_no_warning(self):
        note = self.data / engine_watch.RESTART_FILE
        for text in ("", "[]", "{}", json.dumps({"at": time.time() - 90000}), json.dumps({"at": time.time() + 90000})):
            note.write_text(text, "utf-8")
            self.assertIsNone(engine_watch.last_restart(self.data))

    def test_the_engine_reports_what_runs_and_how_long_it_may(self):
        engine = FaceEngine.__new__(FaceEngine)
        engine._lock, engine._liveness_lock, engine.native_device = InferenceLock(), threading.Lock(), "GPU.0"
        self.assertEqual(engine.running_calls(), [])
        for call, limit in (("detect", CALL_LIMIT), ("embed", CALL_LIMIT), ("faces", PICTURE_LIMIT), (None, PICTURE_LIMIT)):
            with engine._lock(call):
                self.assertEqual([entry[1] for entry in engine.running_calls()], [limit])
        with engine._lock("detect"):
            engine._lock.drain_on_failure()
            self.assertEqual([entry[1] for entry in engine.running_calls()], [DEVICE_CHANGE_LIMIT])
        cpu = SimpleNamespace(providers=lambda: ["CPUExecutionProvider"])
        with engine.liveness_work(cpu):
            self.assertEqual([(entry[0][0], entry[1]) for entry in engine.running_calls()], [("liveness", CALL_LIMIT)])
        self.assertEqual(engine.running_calls(), [])

    def test_each_edition_starts_again_in_its_own_way(self):
        with patch.object(engine_watch.os, "_exit") as leave, patch.object(engine_watch.os, "execv") as replace, \
                patch.object(engine_watch.os, "listdir", return_value=["0", "1", "2", "987654"]), \
                patch.object(engine_watch.os, "set_inheritable", side_effect=OSError) as mark:
            with patch.object(engine_watch.edition, "standalone", return_value=False):
                engine_watch.restart()
            leave.assert_not_called()
            mark.assert_called_once_with(987654, False)
            self.assertEqual(replace.call_args.args[1][1:], ["-m", "app.main"])
            leave.side_effect = SystemExit
            with patch.object(engine_watch.edition, "standalone", return_value=True), self.assertRaises(SystemExit):
                engine_watch.restart()
            leave.assert_called_once_with(1)
            replace.assert_called_once()


class ReturnToDeviceTests(unittest.TestCase):
    def setUp(self):
        self.failing = set()
        def prepare(models, device, *args, precision="f16", **kw):
            if (device, precision) in self.failing:
                raise RuntimeError("still broken")
            return {name: SimpleNamespace(device=device, precision=precision, on_failure=None) for name in models}, 1, 2
        self.prepare = prepare
        with patch("app.native_openvino.prepare_overlap", return_value=True):
            self.engine, *_ = AutoBackendTests().engine(devices=["GPU.0", "CPU"])
        for target in (patch("app.native_openvino.prepare_sessions", side_effect=prepare),
                       patch.object(self.engine, "_compile_around", return_value=AROUND)):
            target.start()
            self.addCleanup(target.stop)

    def fault(self):
        with self.engine._lock("detect"):
            self.engine.native_precision = "f16"
            self.engine._native_failed()

    def test_it_returns_only_when_due_and_quiet(self):
        engine = self.engine
        self.assertFalse(engine.return_due())
        self.fault()
        self.assertEqual((engine.native_precision, engine.fallback_reason), ("f32", "openvino_gpu_runtime_failed"))
        self.assertFalse(engine.return_due())
        engine._return_at = time.monotonic()
        self.assertTrue(engine.return_due())
        slow, generation = engine.app.models["detection"].session, engine.backend_generation
        quiet = threading.Event()
        worker = threading.Thread(daemon=True, target=engine.return_to_start_device, args=(quiet.is_set,))
        worker.start()
        time.sleep(.2)
        self.assertIs(engine.app.models["detection"].session, slow)     # somebody is at the door
        with engine._lock("detect"):                                    # and nobody waits meanwhile
            pass
        quiet.set()
        worker.join(5)
        self.assertEqual((engine.native_device, engine.native_precision, engine.fallback_reason), ("GPU.0", "f16", None))
        self.assertEqual(engine.backend_generation, generation + 1)     # votes from before do not count
        self.assertEqual((engine._around_detector, slow.on_failure), (AROUND, None))
        self.assertEqual(engine.app.models["detection"].session.on_failure, engine._native_failed)
        self.assertFalse(engine.return_due())
        self.assertFalse(engine._lock.report()["overlap"]["enabled"])

    def test_it_does_not_take_the_place_of_a_running_call(self):
        self.fault()
        slow = self.engine.app.models["detection"].session
        with self.engine._lock("detect"):
            worker = threading.Thread(daemon=True, target=self.engine.return_to_start_device, args=(lambda: True,))
            worker.start()
            time.sleep(1.3)
            self.assertIs(self.engine.app.models["detection"].session, slow)
        worker.join(5)
        self.assertEqual(self.engine.native_precision, "f16")

    def test_a_device_that_is_still_broken_is_tried_once_a_day(self):
        self.fault()
        self.failing.add(("GPU.0", "f16"))
        before = self.engine.app.models["detection"].session
        self.assertFalse(self.engine.return_to_start_device(lambda: True))
        self.assertIs(self.engine.app.models["detection"].session, before)
        self.assertEqual(self.engine.fallback_reason, "openvino_gpu_runtime_failed")
        self.assertGreater(self.engine._return_at - time.monotonic(), 86000)
        self.failing.clear()
        self.assertTrue(self.engine.return_to_start_device(lambda: True))
        self.fault()        # it fails again right after the return
        self.assertGreater(self.engine._return_at - time.monotonic(), 86000)

    def test_a_second_fault_while_waiting_wins(self):
        self.fault()
        quiet = threading.Event()
        result = []
        worker = threading.Thread(daemon=True, target=lambda: result.append(self.engine.return_to_start_device(quiet.is_set)))
        worker.start()
        time.sleep(.1)
        with self.engine._lock("detect"):
            self.engine._native_failed()
        now = self.engine.native_device
        quiet.set()
        worker.join(5)
        self.assertEqual((result, self.engine.native_device), ([False], now))
        self.assertEqual(now, "CPU")

    def test_gpu_restore_probes_only_replacement_sessions_and_keeps_generation_fence(self):
        self.fault()
        e = self.engine
        before = e.backend_generation
        checked = []
        def probe(models, around):
            self.assertIsNot(models["detection"].session, e.app.models["detection"].session)
            self.assertIs(around, AROUND)
            self.assertFalse(e._lock.report()["overlap"]["enabled"])
            checked.append(models["detection"].session)
            return True
        with patch("app.native_openvino.prepare_overlap", side_effect=probe):
            self.assertTrue(e.return_to_start_device(lambda: True))
        self.assertIs(checked[0], e.app.models["detection"].session)
        self.assertEqual(e.backend_generation, before + 1)
        self.assertTrue(e._lock.report()["overlap"]["enabled"])
        self.assertFalse(e.recovery_status()["degraded"])

    def test_explicit_serial_mode_is_preserved_after_return(self):
        self.engine._home_overlap = False
        self.fault()
        with patch("app.native_openvino.prepare_overlap") as probe:
            self.assertTrue(self.engine.return_to_start_device(lambda: True))
        probe.assert_not_called()
        self.assertFalse(self.engine._lock.report()["overlap"]["enabled"])
        self.assertFalse(self.engine.recovery_status()["overlap_lost"])

    def test_health_tracks_cpu_after_two_faults_and_overlap_failure(self):
        self.failing.add(("GPU.0", "f32"))
        self.fault()
        e = self.engine
        self.assertEqual(e.native_device, "CPU")
        processor = SimpleNamespace(queue=Mock(qsize=lambda: 0), events={}, audit=None, engine=e)
        with tempfile.TemporaryDirectory() as folder:
            health = RuntimeHealth(Path(folder), processor)
            self.assertTrue(health.report()["checks"]["device_recovery"]["degraded"])
            self.assertTrue(any("device failed" in w for w in health.report()["warnings"]))
            with patch("app.native_openvino.prepare_overlap", return_value=False):
                self.assertTrue(e.return_to_start_device(lambda: True))
            self.assertFalse(e.recovery_status()["degraded"])
            self.assertTrue(any("serial inference" in w for w in health.report()["warnings"]))

    def test_stalled_recovery_waits_for_idle_and_cannot_restart_twice(self):
        self.fault()
        e = self.engine
        entered, release = threading.Event(), threading.Event()
        def blocked(*args, **kwargs):
            entered.set()
            release.wait(10)
            return self.prepare(*args, **kwargs)
        e._return_at = time.monotonic() - 1
        with tempfile.TemporaryDirectory() as folder, patch("faulthandler.dump_traceback"), \
                patch("app.native_openvino.prepare_sessions", side_effect=blocked):
            watch = EngineWatch(e, Path(folder), lambda: True, restart=Mock())
            watch.check()
            try:
                self.assertTrue(entered.wait(3))
                e._return_started -= DEVICE_CHANGE_LIMIT + 1
                self.assertTrue(e.recovery_status()["stalled"])
                watch.check()
                watch.restart.assert_not_called()
                e._return_started -= DEVICE_CHANGE_LIMIT
                watch.idle = lambda: False
                watch.check()
                watch.restart.assert_not_called()
                watch.idle = lambda: True
                watch.check()
                watch.check()
                watch.restart.assert_called_once()
            finally:
                release.set()
                watch.returning.join(5)
            self.assertFalse(e.recovery_status()["stalled"])

    def test_the_watch_starts_one_return_when_it_is_quiet(self):
        go, idle = threading.Event(), [False]
        self.addCleanup(go.set)
        engine = SimpleNamespace(running_calls=lambda: [], return_due=lambda: True,
                                 return_to_start_device=Mock(side_effect=lambda idle: go.wait()))
        watch = EngineWatch(engine, Path("."), idle=lambda: idle[0], restart=Mock())
        watch.check()
        engine.return_to_start_device.assert_not_called()
        idle[0] = True
        for _ in range(3):
            watch.check()
        wait_for(lambda: engine.return_to_start_device.call_count == 1)
        engine.return_to_start_device.assert_called_once()

    def test_the_fault_is_a_visible_warning(self):
        def warnings(reason):
            processor = SimpleNamespace(queue=Mock(qsize=lambda: 0), events={}, audit=None,
                                        engine=SimpleNamespace(fallback_reason=reason))
            with tempfile.TemporaryDirectory() as folder:
                return " ".join(RuntimeHealth(Path(folder), processor).report()["warnings"])
        self.assertIn("device failed", warnings("openvino_gpu_runtime_failed"))
        for reason in (None, "openvino_gpu_unavailable"):
            self.assertNotIn("device failed", warnings(reason))


class DailyTests(unittest.TestCase):
    def run_days(self, moments, clean, **config):
        """The loop of start_auto_backup at these local times ("23 10:00"), one after the other."""
        class Done(BaseException):
            pass
        times = iter([time.strptime("2026-12-" + moment, "%Y-%m-%d %H:%M") for moment in moments])
        now = [next(times)]
        def sleep(_):
            try:
                now[0] = next(times)
            except StopIteration:
                raise Done from None
        clock = SimpleNamespace(strftime=lambda text, at=None: time.strftime(text, at or now[0]),
                                localtime=lambda: now[0], sleep=sleep)
        with patch.object(backup_util, "time", clock), patch.object(backup_util.threading, "Thread") as thread:
            backup_util.start_auto_backup(config, Path("."), clean)
            with self.assertRaises(Done):
                thread.call_args.kwargs["target"]()

    def test_history_is_cleaned_once_a_night(self):
        clean = Mock()
        self.run_days(["23 10:00", "23 23:55"], clean)
        clean.assert_not_called()                                       # the start did it that day
        self.run_days(["23 10:00", "24 02:55", "24 03:00", "24 03:05", "24 23:00", "25 03:01"], clean)
        self.assertEqual(clean.call_count, 2)

    def test_a_failing_clean_up_leaves_the_backup_alone(self):
        with patch.object(backup_util, "write_backup_file") as write, patch.object(backup_util, "prune_backups"), \
                self.assertLogs("faceid", "ERROR"):
            self.run_days(["23 01:00", "24 03:00"], Mock(side_effect=OSError), backup_enabled=True)
        write.assert_called_once()

    def test_main_cleans_the_history_and_its_pictures(self):
        source = (ROOT / "app/main.py").read_text("utf-8")
        body = source.split("def clean_history():")[1].split("start_auto_backup(")[0]
        for call in ('audit.prune(int(cfg["faceid"].get("audit_retention_days", 90)))', "audit._prune_current()"):
            self.assertIn(call, body)
        self.assertIn('start_auto_backup(cfg["faceid"], data_dir, clean_history)', source)


if __name__ == "__main__":
    unittest.main()
