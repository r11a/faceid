"""6.8.0: GPU stream source, CPU fallback, background audit writer, chained stream steps."""
import io
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

import app.live_frames as live_frames
from app.audit import AuditStore
from app.mqtt_listener import EventProcessor
from app.vaapi_source import VaapiCapture, command, parse_showinfo

LINE = ('[Parsed_showinfo_4 @ 0x5581] n:   {n} pts:  {pts} pts_time:{time} duration:1 '
        'pos:-1 fmt:nv12 sar:1/1 s:{w}x{h} i:P iskey:0 type:P\n')


class FakeProcess:
    def __init__(self, frames, width=4, height=3, exit_code=None):
        lines = ''.join(LINE.format(n=i, pts=i * 100, time=i / 10, w=width, h=height)
                        for i in range(frames))
        self.stderr = io.BytesIO(('Input #0, rtsp, from secret-url\n' + lines).encode())
        self.stdout = io.BytesIO(bytes(range(256)) * (frames * width * height * 3 // 256 + 1))
        self.killed = False
        self.exit_code = exit_code

    def poll(self):
        return self.exit_code

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


class VaapiSourceTests(unittest.TestCase):
    def test_showinfo_lines_give_media_time_and_size_only(self):
        self.assertEqual(parse_showinfo(LINE.format(n=3, pts=9000, time='0.3', w=1920, h=1440)),
                         (300.0, 1920, 1440))
        self.assertIsNone(parse_showinfo("Input #0, rtsp, from 'rtsp://user:pass@cam'"))
        self.assertIsNone(parse_showinfo(LINE.format(n=0, pts=0, time=0, w=0, h=10)))

    def test_command_decodes_and_scales_on_the_gpu_and_keeps_aspect(self):
        cmd = command('rtsp://frigate:8554/door', width=1920, step=3, device='/dev/dri/renderD128')
        chain = cmd[cmd.index('-vf') + 1]
        self.assertIn('-hwaccel', cmd)
        self.assertEqual(chain, 'scale_vaapi=w=1920:h=-2,hwdownload,format=nv12,framestep=3,showinfo=checksum=0')
        self.assertEqual(cmd[cmd.index('-vsync') + 1], 'passthrough')
        self.assertLess(cmd.index('-vf'), cmd.index('-vsync'))
        self.assertIn('-nostats', cmd)
        self.assertEqual(cmd[cmd.index('-extra_hw_frames') + 1], '8')
        native = command('u', width=0, step=3, device='d')
        self.assertEqual(native[native.index('-vf') + 1], 'hwdownload,format=nv12,framestep=3,showinfo=checksum=0')
        plain = command('u', width=0, step=3, device='d', checksum_option=False)
        self.assertEqual(plain[plain.index('-vf') + 1], 'hwdownload,format=nv12,framestep=3,showinfo')

    def test_frames_arrive_as_bgr_with_their_media_time(self):
        process = FakeProcess(frames=2)
        capture = VaapiCapture('rtsp://x', popen=lambda *a, **k: process)
        ok, frame = capture.read()
        self.assertTrue(ok)
        self.assertEqual(frame.shape, (3, 4, 3))
        self.assertTrue(frame.flags.writeable)
        self.assertEqual(capture.get(0), 0.0)
        ok, _ = capture.read()
        self.assertTrue(ok)
        self.assertEqual(capture.get(0), 100.0)
        self.assertEqual(capture.frames, 2)
        capture.release()
        self.assertTrue(process.killed)

    def test_a_stream_that_stops_mid_way_is_reported_as_stalled(self):
        import app.vaapi_source as source
        process = FakeProcess(frames=1)
        process.stderr = io.BytesIO(LINE.format(n=0, pts=0, time=0, w=4, h=3).encode())
        with patch.object(source, 'READ_TIMEOUT', .05):
            capture = VaapiCapture('rtsp://x', popen=lambda *a, **k: process)
            capture._thread.join(1)
            while not capture._infos.empty():  # Simulate silence: no end-of-stream marker.
                capture._infos.get_nowait()
            capture._infos.put((0.0, 4, 3))
            self.assertTrue(capture.read()[0])
            self.assertEqual(capture.read(), (False, None))
        self.assertTrue(capture.stalled)

    def test_ended_stream_reports_failure(self):
        capture = VaapiCapture('rtsp://x', popen=lambda *a, **k: FakeProcess(frames=0))
        self.assertEqual(capture.read(), (False, None))
        self.assertFalse(capture.isOpened())

    def test_raw_frame_timeout_terminates_child_after_showinfo_and_partial_pixels(self):
        from app import vaapi_source
        for prior_frames in (0, 1):
            with self.subTest(prior_frames=prior_frames):
                headers = [LINE.format(n=n, pts=n * 100, time=n / 10, w=4, h=3)
                           for n in range(prior_frames + 1)]
                script = '\n'.join(['import sys, time', *(
                    f'sys.stderr.write({line!r}); sys.stdout.buffer.write({pixels!r})'
                    for line, pixels in zip(headers, [bytes(36)] * prior_frames + [bytes(10)])
                ), 'time.sleep(10)'])

                def launch(_command, **kwargs):
                    return subprocess.Popen([sys.executable, '-u', '-c', script], **kwargs)

                with patch.object(vaapi_source, 'OPEN_TIMEOUT', .35), \
                        patch.object(vaapi_source, 'READ_TIMEOUT', .35):
                    capture = VaapiCapture('rtsp://fixture/front', popen=launch)
                    finished, result = threading.Event(), []

                    def read():
                        result.append(capture.read())
                        finished.set()

                    reader = threading.Thread(target=read, daemon=True)
                    try:
                        if prior_frames:
                            self.assertTrue(capture.read()[0])
                        reader.start()
                        self.assertTrue(finished.wait(1.5), 'partial stdout kept the reader blocked')
                        self.assertEqual(result, [(False, None)])
                        self.assertEqual(capture.frames, prior_frames)
                        self.assertEqual(capture.stalled, bool(prior_frames))
                        self.assertIsNotNone(capture.process.poll())
                    finally:
                        capture.release()
                        if reader.ident is not None:
                            reader.join(2)

    def test_live_reader_reopens_without_old_evidence_after_a_partial_frame(self):
        from app import vaapi_source
        script = '''
import sys, time
value = int(sys.argv[1])
for n in range(9):
    print(f"[showinfo] n:{n} pts:{n * 100} pts_time:{n / 10} s:4x3", file=sys.stderr)
    sys.stdout.buffer.write(bytes([value]) * 36)
    time.sleep(.1)
print("[showinfo] n:9 pts:900 pts_time:0.9 s:4x3", file=sys.stderr)
sys.stdout.buffer.write(bytes(10))
time.sleep(10)
'''
        captures = []

        def capture_factory(url, _decode):
            fill = str(len(captures) + 1)

            def launch(_command, **kwargs):
                return subprocess.Popen([sys.executable, '-u', '-c', script, fill], **kwargs)

            capture = VaapiCapture(url, device=None, popen=launch)
            captures.append(capture)
            return capture

        def await_frame(value):
            until = time.monotonic() + 5
            while time.monotonic() < until:
                record = reader.frame_record()
                if record is not None and int(record['image'][0, 0, 0]) == value:
                    return record
                time.sleep(.01)
            self.fail(f'no live frame from connection {value}')

        reader = live_frames.LiveFrameReader('rtsp://fixture/front', capture_factory=capture_factory)
        reader.encode_jpeg = False
        with patch.object(vaapi_source, 'READ_TIMEOUT', .35), \
                patch.object(live_frames, 'frame_detail', return_value={'detail': 'structured'}):
            reader.start()
            try:
                old = await_frame(1)
                recovered = await_frame(2)
                self.assertGreater(recovered['generation'], old['generation'])
                self.assertFalse(reader.record_is_current(old))
                self.assertEqual(reader.report()['reopen_reasons'], {'read_failed': 1})
            finally:
                reader.stop()
                reader.thread.join(2)
        self.assertFalse(reader.thread.is_alive())
        for capture in captures:
            capture._raw_thread.join(1)
            self.assertFalse(capture._raw_thread.is_alive())
            self.assertIsNotNone(capture.process.poll())


class GpuFallbackTests(unittest.TestCase):
    def setUp(self):
        state = patch.multiple(live_frames, _gpu={'checksum': None, 'active_logged': False, 'stall_logged': 0.0},
                               _gpu_failures=OrderedDict())
        state.start()
        self.addCleanup(state.stop)

    def test_intel_decoder_discovery_prefers_identified_accessible_node(self):
        from app import vaapi_source
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev, sysfs = root / "dev", root / "sys"
            dev.mkdir()
            for name, vendor in (("renderD128", "0x10de"), ("renderD129", "0x8086")):
                (dev / name).touch()
                device = sysfs / name / "device"
                device.mkdir(parents=True)
                (device / "vendor").write_text(vendor)
            self.assertEqual(vaapi_source.render_device(dev, sysfs), str(dev / "renderD129"))
            (dev / "renderD129").unlink()
            self.assertIsNone(vaapi_source.render_device(dev, sysfs))
            (sysfs / "renderD128" / "device" / "vendor").unlink()
            self.assertEqual(vaapi_source.render_device(dev, sysfs), str(dev / "renderD128"))
            with patch.object(vaapi_source.os, "access", return_value=False):
                self.assertIsNone(vaapi_source.render_device(dev, sysfs))

    def test_gpu_source_is_used_and_alternates_the_showinfo_variant(self):
        with patch.object(live_frames, 'GPU_DECODE', True), \
                patch.object(live_frames, 'render_device', return_value='/dev/dri/renderD128'), \
                patch.object(live_frames, 'VaapiCapture', side_effect=[OSError, Mock()]) as gpu, \
                patch.object(live_frames.cv2, 'VideoCapture') as cpu:
            live_frames.open_capture('rtsp://x')
            live_frames.open_capture('rtsp://x')
        self.assertEqual([c.kwargs['checksum_option'] for c in gpu.call_args_list], [True, False])
        cpu.assert_called_once()

    def test_gpu_source_is_retried_when_its_backoff_expires(self):
        url = 'rtsp://fixture/retry'
        healthy = Mock()
        with patch.object(live_frames, 'GPU_DECODE', True), \
                patch.object(live_frames, 'render_device', return_value='/dev/dri/renderD128'), \
                patch.object(live_frames, 'VaapiCapture', side_effect=[OSError, OSError, OSError, healthy]), \
                patch.object(live_frames.cv2, 'VideoCapture') as cpu, \
                patch.object(live_frames.time, 'monotonic', return_value=1000) as clock:
            for _ in range(3):
                live_frames.open_capture(url)
            clock.return_value = 1599
            self.assertIs(live_frames.open_capture(url), cpu.return_value)
            clock.return_value = 1600
            self.assertIs(live_frames.open_capture(url), healthy)

    def test_one_sources_zero_frame_failures_leave_other_sources_on_gpu(self):
        failed_url = 'rtsp://fixture/failed'
        healthy_url = 'rtsp://fixture/healthy'

        class Capture(VaapiCapture):
            def __init__(self, url, **kwargs):
                super().__init__(url, **kwargs, popen=lambda *a, **k: FakeProcess(frames=0, exit_code=1))

        with patch.object(live_frames, 'GPU_DECODE', True), \
                patch.object(live_frames, 'render_device', return_value='/dev/dri/renderD128'), \
                patch.object(live_frames, 'VaapiCapture', Capture), \
                patch.object(live_frames.cv2, 'VideoCapture') as cpu:
            for _ in range(3):
                reader = live_frames.LiveFrameReader(failed_url)
                with patch.object(reader.stopped, 'wait', return_value=True):
                    reader.run()
            self.assertIs(live_frames.open_capture(failed_url), cpu.return_value)
            healthy = live_frames.open_capture(healthy_url)
            self.assertIsInstance(healthy, Capture)
            healthy.release()

    def test_success_keeps_gpu_and_remembers_the_working_command(self):
        device = '/dev/dri/renderD128'
        failed_url = 'rtsp://fixture/failed'
        healthy_url = 'rtsp://fixture/healthy'
        ok = SimpleNamespace(device=device, frames=5, checksum_option=False)
        with patch.object(live_frames, 'VaapiCapture', SimpleNamespace):
            for _ in range(3):
                live_frames._gpu_result(failed_url, None, device=device)
            live_frames._gpu_result(healthy_url, ok)
        with patch.object(live_frames, 'GPU_DECODE', True), \
                patch.object(live_frames, 'render_device', return_value=device), \
                patch.object(live_frames, 'VaapiCapture') as gpu, \
                patch.object(live_frames.cv2, 'VideoCapture') as cpu:
            self.assertIs(live_frames.open_capture(failed_url), cpu.return_value)
            self.assertIs(live_frames.open_capture(healthy_url), gpu.return_value)
        self.assertIs(gpu.call_args.kwargs['checksum_option'], False)

    def test_custom_factory_counts_only_hardware_failures(self):
        for device in (None, "/dev/dri/renderD128"):
            reader = live_frames.LiveFrameReader("rtsp://fixture/front")
            capture = VaapiCapture("rtsp://fixture/front", device=device,
                                   popen=lambda *a, **k: FakeProcess(frames=0, exit_code=1))
            reader.capture_factory = lambda *args: capture
            with patch.object(reader.stopped, 'wait', return_value=True):
                reader.run()
            self.assertEqual(len(live_frames._gpu_failures), int(device is not None))

    def test_cpu_decoder_is_used_when_gpu_decode_is_off(self):
        with patch.object(live_frames, 'GPU_DECODE', False), \
                patch.object(live_frames, 'VaapiCapture') as gpu, \
                patch.object(live_frames.cv2, 'VideoCapture') as cpu:
            live_frames.open_capture('rtsp://x')
        gpu.assert_not_called()
        cpu.assert_called_once()


class AuditWriterTests(unittest.TestCase):
    def processor(self, root):
        processor = EventProcessor.__new__(EventProcessor)
        processor.audit = AuditStore(Path(root) / 'audit.db')
        processor.audit_async = True
        self.addCleanup(lambda: processor.__dict__.get('_audit_executor') and
                        processor._audit_executor.shutdown(wait=True))
        return processor

    def test_queued_writes_keep_order_and_sample_time_and_flush_waits(self):
        with tempfile.TemporaryDirectory() as root:
            processor = self.processor(root)
            order, gate = [], threading.Event()
            processor._audit_later(lambda: (gate.wait(2), order.append(1)))
            processor._audit_later(order.append, 2)
            self.assertEqual(order, [])  # The caller did not wait for the writes.
            gate.set()
            processor._audit_flush()
            self.assertEqual(order, [1, 2])
            processor._audit_later(processor.audit.observation, 'e1', 1, 'liveness_pending', ts=123.0)
            processor._audit_flush()
            with processor.audit._connection() as con:
                self.assertEqual(con.execute('SELECT ts FROM observations').fetchone()[0], 123.0)
            processor._audit_executor.shutdown(wait=True)

    def test_slow_pending_write_cannot_overwrite_final_evidence(self):
        processor = EventProcessor.__new__(EventProcessor)
        processor.audit_async = True
        gate, finished = threading.Event(), threading.Event()
        writes = []
        processor._audit_later(lambda: (gate.wait(5), writes.append("pending")))
        def finalize():
            processor._audit_flush(timeout=.01)
            writes.append("final")
            finished.set()
        thread = threading.Thread(target=finalize)
        thread.start()
        try:
            self.assertFalse(finished.wait(.1))
        finally:
            gate.set()
            thread.join(5)
            processor._audit_executor.shutdown(wait=True)
        self.assertEqual(writes, ["pending", "final"])
        self.assertTrue(finished.is_set())

    def test_full_audit_queue_never_blocks_and_keeps_final_writes_in_order(self):
        # 7.6.11: the blocking queue was what froze recognition for 13 s on 17 Dec 2026.
        processor = EventProcessor.__new__(EventProcessor)
        processor.audit_async = True
        gate, submitted = threading.Event(), threading.Event()
        writes = []
        with patch("app.mqtt_listener.AUDIT_QUEUE_LIMIT", 2):
            processor._audit_later(lambda: (gate.wait(5), writes.append(1)))
            time.sleep(.05)
            processor._audit_later(writes.append, 2)
            processor._audit_later(writes.append, 3)

            def submit():
                processor._audit_later(writes.append, 4)            # dropped: the queue is full
                processor._audit_later(writes.append, 5, _final=True)
                submitted.set()
            thread = threading.Thread(target=submit)
            thread.start()
            try:
                self.assertTrue(submitted.wait(1))
            finally:
                gate.set()
                thread.join(5)
                processor._audit_flush()
                processor._audit_executor.shutdown(wait=True)
        self.assertEqual(writes, [1, 2, 3, 5])
        self.assertEqual(processor.history_status()['writer']['dropped'], 1)

    def test_inline_without_the_option(self):
        processor = EventProcessor.__new__(EventProcessor)
        calls = []
        processor._audit_later(calls.append, 1)
        self.assertEqual(calls, [1])


class ChainedStepTests(unittest.TestCase):
    def test_a_step_that_used_a_frame_schedules_the_next_at_once(self):
        from app.stream_observation import StreamObservations
        processor = SimpleNamespace(engine=None)
        streams = StreamObservations(processor)
        self.addCleanup(streams.executor.shutdown, wait=True)
        streams.executor = Mock()
        streams.sessions['e'] = {'camera': 'door', 'st': {}}
        streams._step = lambda camera: streams.counters.__setitem__(
            'frames_admitted', streams.counters['frames_admitted'] + 1)
        streams._work('door')
        streams.executor.submit.assert_called_once_with(streams._work, 'door')
        streams.executor.submit.reset_mock()
        streams._step = lambda camera: None  # No new frame: wait for the regular tick.
        streams._work('door')
        streams.executor.submit.assert_not_called()


if __name__ == '__main__':
    unittest.main()
