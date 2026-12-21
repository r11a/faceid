"""GPU (VAAPI) decoding of a live RTSP stream through the system FFmpeg.

The OpenCV wheel bundles an FFmpeg without VAAPI, so a full-resolution H.265
stream is decoded on the CPU and falls behind on small cores. This source runs
the distribution FFmpeg instead: the GPU decodes and scales, FFmpeg's
``showinfo`` reports each output frame's media time, and frames arrive as BGR
arrays. It mimics the part of ``cv2.VideoCapture`` the reader uses, so the
reader's freshness and backlog rules apply unchanged.
"""
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time

import numpy as np

POS_MSEC = 0  # cv2.CAP_PROP_POS_MSEC
OPEN_TIMEOUT = 6.0   # seconds to the first frame (RTSP connect and keyframe)
READ_TIMEOUT = 1.5   # seconds between frames before the stream counts as stalled
PIPE_BYTES = 1 << 20
_SHOWINFO = re.compile(r'\bn:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:\s*(-?[0-9.]+)')
_SIZE = re.compile(r'\bs:(\d+)x(\d+)\b')


def render_device(dev_root=Path("/dev/dri"), sys_root=Path("/sys/class/drm")):
    """Prefer an accessible Intel node. A container may hide the legacy node's PCI metadata."""
    legacy = None
    for node in sorted(dev_root.glob("renderD[0-9]*")):
        if not node.name[7:].isdigit() or not os.access(node, os.R_OK | os.W_OK):
            continue
        try:
            vendor = (sys_root / node.name / "device" / "vendor").read_text().strip().lower()
        except OSError:
            if node.name == "renderD128":
                legacy = str(node)
            continue
        if vendor == "0x8086":
            return str(node)
    return legacy


def parse_showinfo(line):
    """Return (pts_ms, width, height) from one showinfo frame line, else None."""
    if 'showinfo' not in line:
        return None
    frame, size = _SHOWINFO.search(line), _SIZE.search(line)
    if not frame or not size:
        return None
    width, height = int(size.group(1)), int(size.group(2))
    if not 0 < width <= 8192 or not 0 < height <= 8192:
        return None
    return float(frame.group(3)) * 1000.0, width, height


def command(url, *, width, step, device, checksum_option=True):
    showinfo = 'showinfo=checksum=0' if checksum_option else 'showinfo'
    if device:
        scale = [f'scale_vaapi=w={int(width)}:h=-2'] if width else []
        # Thin by frame count after hwdownload: timestamp-based pacing reacts to the
        # restream's connect-time timestamp jumps, and GPU-side filters hold surfaces.
        chain = ','.join([*scale, 'hwdownload', 'format=nv12', f'framestep={int(step)}', showinfo])
        acceleration = ['-hwaccel', 'vaapi', '-hwaccel_device', device, '-hwaccel_output_format', 'vaapi',
                        '-extra_hw_frames', '8']
    else:
        # S4: no GPU. FFmpeg decodes on the processor and hands over only every step-th
        # frame (scaled after thinning), instead of every frame through OpenCV.
        scale = [f'scale=w={int(width)}:h=-2'] if width else []
        chain = ','.join([f'framestep={int(step)}', *scale, showinfo])
        acceleration = ['-threads', '2']
    return ['ffmpeg', '-hide_banner', '-nostdin', '-nostats', '-loglevel', 'info',
            *acceleration,
            '-rtsp_transport', 'tcp', '-timeout', '5000000', '-i', url,
            # One output frame per showinfo line: the reader takes exactly one frame per
            # report, so FFmpeg must never duplicate or drop frames at the output.
            '-an', '-sn', '-dn', '-vf', chain, '-vsync', 'passthrough',
            '-pix_fmt', 'bgr24', '-f', 'rawvideo', 'pipe:1']


def _widen_pipe(stream):
    """7.6.6: a frame is about 6 MB. Linux's 64 KB pipe needs some 95 reads for it, each
    waiting for busy Python threads; 1 MB is the most an ordinary process may ask for."""
    try:
        import fcntl
        fcntl.fcntl(stream.fileno(), fcntl.F_SETPIPE_SZ, PIPE_BYTES)
    except (ImportError, AttributeError, OSError, ValueError):
        pass  # the reader works the same with the normal pipe


class VaapiCapture:
    """Minimal ``cv2.VideoCapture`` stand-in: isOpened, read, get(POS_MSEC), release."""

    def __init__(self, url, *, width=0, step=3, device='/dev/dri/renderD128',
                 checksum_option=True, popen=subprocess.Popen):
        env = {**os.environ, 'LIBVA_DRIVER_NAME': os.environ.get('LIBVA_DRIVER_NAME', 'iHD')}
        # stderr carries the URL in FFmpeg's banner: it is parsed, never logged.
        self.process = popen(command(url, width=width, step=step, device=device,
                                     checksum_option=checksum_option),
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=env, bufsize=0)
        _widen_pipe(self.process.stdout)
        self.device = device
        self.checksum_option = checksum_option
        self.decode_width, self.decode_step = width, step
        self.stalled = False
        self.frames = 0
        self.position_ms = float('nan')
        self._open = True
        self._released = False
        self._release_lock = threading.Lock()
        self._infos = queue.Queue(maxsize=32)
        self._read_sizes = queue.Queue(maxsize=1)
        self._raw_frames = queue.Queue(maxsize=1)
        self._thread = threading.Thread(target=self._parse_stderr, daemon=True,
                                        name='faceid-vaapi-info')
        # One worker per subprocess keeps pipe reads interruptible even on
        # platforms where select() does not support subprocess pipes.
        self._raw_thread = threading.Thread(target=self._read_stdout, daemon=True,
                                            name='faceid-vaapi-pixels')
        self._thread.start()
        self._raw_thread.start()

    def _parse_stderr(self):
        try:
            for raw in iter(self.process.stderr.readline, b''):
                if not self._open:
                    break
                info = parse_showinfo(raw.decode('utf-8', 'replace'))
                if info is not None:
                    try:
                        self._infos.put(info, timeout=READ_TIMEOUT)
                    except queue.Full:
                        break
        except (OSError, ValueError):
            pass
        finally:
            try:
                self._infos.put_nowait(None)
            except queue.Full:
                pass

    def isOpened(self):
        return self._open and self.process.poll() is None

    def _read_exact(self, size):
        buffer = bytearray(size)
        view, filled = memoryview(buffer), 0
        while filled < size:
            count = self.process.stdout.readinto(view[filled:])
            if not count:
                return None
            filled += count
        return buffer

    def _read_stdout(self):
        while self._open:
            size = self._read_sizes.get()
            if size is None or not self._open:
                return
            try:
                data = self._read_exact(size)
            except (OSError, ValueError):
                data = None
            try:
                self._raw_frames.put_nowait(data)
            except queue.Full:  # release() has already woken the reader.
                return
            if data is None:
                return

    def read(self):
        if not self._open:
            return False, None
        timeout = READ_TIMEOUT if self.frames else OPEN_TIMEOUT
        deadline = time.monotonic() + timeout
        try:
            info = self._infos.get(timeout=timeout)
            if info is None or not self._open:
                self.release()
                return False, None
            position_ms, width, height = info
            self._read_sizes.put_nowait(width * height * 3)
            data = self._raw_frames.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            self.stalled = self.frames > 0
            data = None
        except queue.Full:  # release() raced with submission of the read size.
            data = None
        if data is None or not self._open:
            self.release()
            return False, None
        self.frames += 1
        self.position_ms = position_ms
        return True, np.frombuffer(data, np.uint8).reshape(height, width, 3)

    def get(self, prop):
        return self.position_ms if prop == POS_MSEC else 0.0

    def release(self):
        with self._release_lock:
            if self._released:
                return
            self._released = True
            self._open = False
            for pending in (self._infos, self._read_sizes, self._raw_frames):
                try:
                    pending.put_nowait(None)
                except queue.Full:
                    pass
            try:
                self.process.kill()
            except OSError:
                pass
            try:
                self.process.wait(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                pass
            for stream in (self.process.stdout, self.process.stderr):
                try:
                    stream.close()
                except (OSError, AttributeError):
                    pass
