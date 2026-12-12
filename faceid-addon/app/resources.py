"""6.9.8 resources: per-camera CPU/GPU view, floating dial preference and native detector test.

Measurement only. Nothing here changes recognition, association, liveness, thresholds or
Access1 requests; the native detector test never starts a recognition.

Where the numbers come from (Linux /proc and /sys, read on request, no background thread):
- decode CPU per camera: the camera's stream reader thread is given an OS name; threads it starts
  (OpenCV/FFmpeg decode helpers, the VAAPI log reader) inherit that name. The GPU decode FFmpeg
  process of the camera is added by its pid.
- GPU per camera: the kernel's per-client DRM counters (/proc/<pid>/fdinfo, drm-engine-*) of the
  camera's FFmpeg process. Whole-iGPU busy (including Frigate) from the RC6 idle residency.
- recognition time per camera: wall time of the engine and liveness calls made for that camera
  (the event workers carry the camera name; nested calls are counted once).
"""
import contextvars
import ctypes
import itertools
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

log = logging.getLogger("faceid.resources")

PREFERENCES_FILE = "ui_preferences.json"
PREFERENCE_DEFAULTS = {"resource_dial": True}
NATIVE_TAG = "native-test"
OTHER_TAG = "other"
_PROC = Path("/proc")
_SYS_DRM = Path("/sys/class/drm")
_CAMERA = contextvars.ContextVar("faceid_resource_camera", default=None)
_names = itertools.count(1)
_depth = threading.local()


# ---------- thread naming and camera tags ----------

def name_os_thread(prefix="fidr"):
    """Give the calling OS thread a short name; threads it starts inherit it (Linux only)."""
    name = f"{prefix}{next(_names)}"[:15]
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(15, name.encode(), 0, 0, 0) != 0:  # PR_SET_NAME
            return None
        return name
    except Exception:
        return None


def tagged(camera, function):
    """Run `function` with its engine and liveness time counted for `camera`."""
    def run(*args, **kwargs):
        token = _CAMERA.set(camera)
        try:
            return function(*args, **kwargs)
        finally:
            _CAMERA.reset(token)
    return run


class camera_tag:
    """Context manager form of `tagged` (for worker loops)."""

    def __init__(self, camera):
        self.camera, self.token = camera, None

    def __enter__(self):
        self.token = _CAMERA.set(self.camera)
        return self

    def __exit__(self, *exc):
        _CAMERA.reset(self.token)
        return False


class Usage:
    """Cumulative milliseconds of engine/liveness calls per camera tag."""

    def __init__(self):
        self.lock = threading.Lock()
        self.ms = defaultdict(float)
        self.calls = defaultdict(int)

    def add(self, camera, ms):
        with self.lock:
            self.ms[camera] += ms
            self.calls[camera] += 1

    def totals(self):
        with self.lock:
            return dict(self.ms), dict(self.calls)


USAGE = Usage()


def instrument(target, names):
    """Wrap instance methods so their wall time is counted for the current camera tag."""
    for name in names:
        function = getattr(target, name, None)
        if not callable(function) or getattr(function, "_faceid_resource_timed", False):
            continue

        def timed(*args, _function=function, **kwargs):
            if getattr(_depth, "active", False):
                return _function(*args, **kwargs)
            _depth.active = True
            started = time.perf_counter()
            try:
                return _function(*args, **kwargs)
            finally:
                _depth.active = False
                USAGE.add(_CAMERA.get() or OTHER_TAG, (time.perf_counter() - started) * 1000)
        timed._faceid_resource_timed = True
        setattr(target, name, timed)


def instrument_processor(engine, liveness=None):
    instrument(engine, ("faces", "detect_faces", "detect_frame_record", "embed_face"))
    if liveness is not None:
        instrument(liveness, ("analyze",))


# ---------- /proc and /sys readers ----------

def _ticks():
    try:
        return os.sysconf("SC_CLK_TCK")
    except (AttributeError, ValueError, OSError):
        return 100


def _stat_jiffies(path):
    try:
        parts = Path(path).read_text().rsplit(")", 1)[1].split()
        return int(parts[11]) + int(parts[12])
    except (OSError, IndexError, ValueError):
        return None


def _system_cpu():
    try:
        fields = [int(value) for value in (_PROC / "stat").read_text().split("\n", 1)[0].split()[1:]]
    except (OSError, ValueError):
        return None
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
    return sum(fields) - idle, sum(fields)


def _threads(pid="self"):
    """OS thread name -> CPU jiffies of all threads with that name."""
    result = defaultdict(int)
    try:
        tasks = list((_PROC / str(pid) / "task").iterdir())
    except OSError:
        return {}
    for task in tasks:
        try:
            name = (task / "comm").read_text().strip()
        except OSError:
            continue
        jiffies = _stat_jiffies(task / "stat")
        if jiffies is not None:
            result[name] += jiffies
    return dict(result)


_ENGINE = re.compile(r"drm-engine-([a-z-]+):\s+(\d+)\s*ns")
_CAPACITY = re.compile(r"drm-engine-capacity-([a-z-]+):\s+(\d+)")
_CLIENT = re.compile(r"drm-client-id:\s+(\d+)")


def _gpu_busy_ns(pid):
    """Engine class -> busy ns for every DRM client of `pid` (each client counted once)."""
    busy, capacity, seen = defaultdict(int), {}, set()
    try:
        entries = list((_PROC / str(pid) / "fdinfo").iterdir())
    except OSError:
        return None
    found = False
    for entry in entries:
        try:
            text = entry.read_text()
        except OSError:
            continue
        client = _CLIENT.search(text)
        if client is None:
            continue
        if client.group(1) in seen:
            continue
        seen.add(client.group(1))
        found = True
        for engine, value in _ENGINE.findall(text):
            busy[engine] += int(value)
        for engine, value in _CAPACITY.findall(text):
            capacity[engine] = max(1, int(value))
    return {"busy": dict(busy), "capacity": capacity} if found else None


def _rc6_ms():
    """Whole-iGPU idle (RC6) residency in ms, or None when the kernel does not expose it."""
    for pattern in ("card*/gt/gt0/rc6_residency_ms", "card*/power/rc6_residency_ms"):
        for path in sorted(_SYS_DRM.glob(pattern)):
            try:
                return int(path.read_text().strip())
            except (OSError, ValueError):
                continue
    return None


# ---------- monitor ----------

def _effective_decode(camera):
    from . import live_frames
    decode = live_frames.CAMERA_DECODE.get(camera)
    gpu, width, step = decode or (live_frames.GPU_DECODE, live_frames.DECODE_WIDTH, live_frames.DECODE_STEP)
    return {"gpu_decode": gpu, "decode_width": width, "decode_step": step,
            "source": "camera" if decode else "global"}


class ResourceMonitor:
    """Builds the dial and Resources page view from two samples (deltas)."""
    CACHE_SECONDS = 1.0
    STALE_SECONDS = 10.0

    def __init__(self, processor, native_test=None):
        self.processor = processor
        self.native_test = native_test
        self.lock = threading.Lock()
        self.previous = None
        self.cache = None
        self.cache_at = 0.0

    def _readers(self):
        frigate = getattr(self.processor, "frigate", None)
        observations = getattr(self.processor, "stream_observations", None)
        native = getattr(observations, "native", None)
        pools = ((getattr(frigate, "live_frames", None), False), (getattr(native, "pool", None), True))
        result = {}
        for pool, is_native in pools:
            if pool is None:
                continue
            with pool.lock:
                for camera, reader in pool.readers.items():
                    capture = getattr(reader, "_capture", None)
                    consumers = {"native": is_native,
                                 "page": camera in pool.regular_sources,
                                 "event": not is_native and camera in pool.observation_sources,
                                 "preview": camera in pool.calibration_sources,
                                 "warm": camera in pool.lingering,
                                 "kept": camera in getattr(pool, "kept_sources", {})}
                    items = result.setdefault(camera, {})
                    key = id(reader)
                    if key in items:
                        items[key]["consumers"].update({k: True for k, used in consumers.items() if used})
                        continue
                    items[key] = {"reader": reader, "consumers": consumers,
                                  "thread": getattr(reader, "os_thread_name", None),
                                  "pid": getattr(getattr(capture, "process", None), "pid", None),
                                  "decoder": ("gpu" if getattr(capture, "device", None) else "cpu")
                                             if capture is not None and (not getattr(capture, "device", None) or capture.frames) else None}
        return result

    def _sample(self):
        readers = self._readers()
        items = [item for group in readers.values() for item in group.values()]
        pids = {item["pid"] for item in items if item["pid"]}
        return {
            "t": time.monotonic(),
            "system": _system_cpu(),
            "process": _stat_jiffies(_PROC / "self" / "stat"),
            "threads": _threads(),
            "children": {pid: _stat_jiffies(_PROC / str(pid) / "stat") for pid in pids},
            "child_gpu": {pid: _gpu_busy_ns(pid) for pid in pids},
            "process_gpu": _gpu_busy_ns("self"),
            "rc6": _rc6_ms(),
            "frames": {id(item["reader"]): getattr(item["reader"], "frames", 0) for item in items},
            "usage": USAGE.totals()[0],
            "readers": readers,
        }

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            if self.cache is not None and now - self.cache_at < self.CACHE_SECONDS:
                return self.cache
            if self.previous is None or now - self.previous["t"] > self.STALE_SECONDS:
                self.previous = self._sample()
                time.sleep(0.5)
            current = self._sample()
            report = self._report(self.previous, current)
            self.previous, self.cache, self.cache_at = current, report, time.monotonic()
            return report

    def _report(self, before, after):
        dt = max(1e-3, after["t"] - before["t"])
        hz = _ticks()

        def cpu_pct(a, b):
            return round(100 * (b - a) / hz / dt, 1) if a is not None and b is not None and b >= a else None

        def gpu_pct(a, b):
            if not a or not b:
                return None
            result = {}
            for engine in ("video", "render", "video-enhance"):
                if engine in b["busy"]:
                    delta = b["busy"][engine] - a["busy"].get(engine, b["busy"][engine])
                    capacity = b["capacity"].get(engine, 1)
                    result[engine] = round(max(0.0, min(100.0, 100 * delta / (dt * 1e9 * capacity))), 1)
            return result

        cameras = []
        decode_total = 0.0
        names = set(after["readers"])
        profiles = getattr(self.processor, "camera_profiles", None)
        configured = set(profiles.all()) if profiles else set()
        names |= {name for name in configured if self._enabled(name)}
        names |= {name for name in after["usage"] if name not in (OTHER_TAG, NATIVE_TAG)}
        for camera in sorted(names):
            group = after["readers"].get(camera, {})
            items = group.values()
            threads = {item["thread"] for item in items if item["thread"]}
            pids = {item["pid"] for item in items if item["pid"]}
            parts = [cpu_pct(before["threads"].get(thread), after["threads"].get(thread)) for thread in threads]
            parts.extend(cpu_pct(before["children"].get(pid), after["children"].get(pid)) for pid in pids)
            measured = [value for value in parts if value is not None]
            decode = round(sum(measured), 1) if measured else None
            decode_total += decode or 0.0
            gpu = {}
            for pid in pids:
                counters = gpu_pct(before["child_gpu"].get(pid), after["child_gpu"].get(pid)) or {}
                for name, value in counters.items():
                    gpu[name] = round(min(100.0, gpu.get(name, 0.0) + value), 1)
            recognition = round(max(0.0, after["usage"].get(camera, 0.0) - before["usage"].get(camera, 0.0)) / dt, 1)
            frames = sum(max(0, after["frames"][key] - before["frames"][key])
                         for key in group if key in before["frames"] and key in after["frames"])
            reports = [item["reader"].report() for item in items]
            report = next((r for r in reports if r.get("state") == "streaming"), reports[0] if reports else {})
            consumers = {name: True for item in items for name, used in item["consumers"].items() if used}
            decoders = {item["decoder"] for item in items if item["decoder"]}
            # 6.9.9: CPU (decode) and engine time are separate; engine time is GPU or CPU work,
            # shown as a percentage of one engine's time, never as CPU.
            engine = round(recognition / 10, 1)
            cameras.append({
                "camera": camera,
                "active": bool(group),
                "reader_count": len(group),
                "state": report.get("state", "idle"),
                "width": report.get("width"), "height": report.get("height"),
                "fps": round(frames / dt, 1) if group else None,
                "decoder": "mixed" if len(decoders) > 1 else next(iter(decoders), None),
                "consumers": consumers,
                "decode_cpu_pct": decode,
                "gpu": gpu or None,
                "recognition_ms_per_s": recognition,
                "engine_pct": engine,
                "config": self._config(camera),
            })
        # Each camera's share of FaceID's per-camera work (decode CPU + engine time), for the dial.
        work = [(item["decode_cpu_pct"] or 0.0) + item["engine_pct"] for item in cameras]
        total_work = sum(work)
        for item, value in zip(cameras, work):
            item["share_pct"] = round(100 * value / total_work, 1) if total_work > 0 else 0.0
        process = cpu_pct(before["process"], after["process"])
        children = sum(value for camera in after["children"]
                       if (value := cpu_pct(before["children"].get(camera), after["children"].get(camera))) is not None)
        system = None
        if before["system"] and after["system"]:
            busy = after["system"][0] - before["system"][0]
            total = after["system"][1] - before["system"][1]
            system = round(100 * busy / total, 1) if total > 0 else None
        igpu = None
        if before["rc6"] is not None and after["rc6"] is not None:
            idle_ms = after["rc6"] - before["rc6"]
            igpu = round(max(0.0, min(100.0, 100 - 100 * idle_ms / (dt * 1000))), 1)
        faceid_gpu = gpu_pct(before["process_gpu"], after["process_gpu"])
        native = None
        if self.native_test is not None and self.native_test.running():
            thread = after["threads"].get(NativeDetectorTest.THREAD_NAME)
            native = {"cpu_pct": cpu_pct(before["threads"].get(NativeDetectorTest.THREAD_NAME), thread),
                      "detection_ms_per_s": round(max(0.0, after["usage"].get(NATIVE_TAG, 0.0)
                                                      - before["usage"].get(NATIVE_TAG, 0.0)) / dt, 1),
                      "camera": self.native_test.camera}
        faceid_cpu = round((process or 0.0) + children, 1) if process is not None else None
        return {
            "measured_seconds": round(dt, 2),
            "cores": os.cpu_count() or 1,
            "system_cpu_pct": system,
            "faceid_cpu_pct": faceid_cpu,
            "faceid_other_cpu_pct": round(max(0.0, faceid_cpu - decode_total), 1) if faceid_cpu is not None else None,
            "faceid_gpu": faceid_gpu,
            "igpu_busy_pct": igpu,
            "other_recognition_ms_per_s": round(max(0.0, after["usage"].get(OTHER_TAG, 0.0)
                                                    - before["usage"].get(OTHER_TAG, 0.0)) / dt, 1),
            "cameras": cameras,
            "native_test": native,
        }

    def _enabled(self, camera):
        check = getattr(self.processor, "camera_enabled", None)
        try:
            return bool(check(camera)) if callable(check) else True
        except Exception:
            return True

    def _config(self, camera):
        profiles = getattr(self.processor, "camera_profiles", None)
        profile = profiles.get(camera) if profiles else {}
        frigate = getattr(self.processor, "frigate", None)
        restream = None
        try:
            restream = frigate._main_stream(camera) if frigate is not None else None
        except Exception:
            restream = None
        return {
            "enabled": self._enabled(camera),
            "observation_source": profile.get("observation_source"),
            "restream": restream,
            "restream_chosen": profile.get("restream_alias"),
            "decode": _effective_decode(camera),
            "min_face_px": profile.get("min_face_px"),
            "night_min_face_px": profile.get("night_min_face_px"),
            "recognition_mode": profile.get("recognition_mode"),
            "liveness_mode": profile.get("liveness_mode"),
            "role": profile.get("role"),
            "fast_recognition": profile.get("fast_recognition"),
            "high_resolution": profile.get("high_resolution"),
            "keep_open": bool(profile.get("keep_open")),
            "event_source": profile.get("event_source", "frigate"),
            "native_shadow": bool(profile.get("native_shadow")),
        }


# ---------- UI preferences ----------

def read_preferences(data_dir: Path) -> dict:
    try:
        stored = json.loads((Path(data_dir) / PREFERENCES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = {}
    stored = stored if isinstance(stored, dict) else {}
    return {key: stored[key] if type(stored.get(key)) is type(default) else default
            for key, default in PREFERENCE_DEFAULTS.items()}


def write_preferences(data_dir: Path, changes: dict) -> dict:
    if not isinstance(changes, dict) or not changes or set(changes) - set(PREFERENCE_DEFAULTS):
        raise ValueError("unknown preference")
    for key, value in changes.items():
        if type(value) is not type(PREFERENCE_DEFAULTS[key]):
            raise ValueError(f"{key} has the wrong type")
    value = {**read_preferences(data_dir), **changes}
    path = Path(data_dir) / PREFERENCES_FILE
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=1), encoding="utf-8")
    temporary.replace(path)
    return value


# ---------- native detector test (port of the standalone spike, measurement only) ----------

class NativeDetectorTest:
    """FaceID's face detector on a camera's restream at a fixed rate, Frigate events as reference.

    Never starts a recognition or an Access1 request and changes no setting. It runs at background
    priority and pauses its own detection while a person event uses any stream, so pass timings are
    unaffected; during that time it records the faces the live recognition already detected on the
    tested camera (6.9.9, no extra model work). While it runs it keeps that camera's video open and
    holds the single preview slot. Face times are frame arrival times, not detection end.
    Writes JSON lines (same record types as the standalone spike: start, face, window, frigate, end).
    """
    RATES = (2, 4, 8)
    MAX_MINUTES = 24 * 60
    KEEP_LOGS = 5
    THREAD_NAME = "fidnative"
    MATCH_SECONDS = 10.0

    def __init__(self, processor, engine, data_dir: Path):
        self.processor, self.engine = processor, engine
        self.folder = Path(data_dir) / "native-test"
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.camera = None
        self._reset()

    def _reset(self):
        self.fps = None
        self.started_at = self.ends_at = None
        self.path = None
        self.frames = self.face_frames = self.yielded = self.live_frames = 0
        self.paused_seconds = 0.0
        self.run_started = None      # monotonic start of the detection loop (achieved rate)
        self.det_ms = deque(maxlen=2000)
        self.sightings = []          # [first_face_t, last_face_t, matched_event_id]
        self.frigate = {}            # event id -> start_time
        self.finish_reason = None
        self.error = None

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self, camera, fps, minutes):
        if fps not in self.RATES:
            raise ValueError("fps must be 2, 4 or 8")
        if type(minutes) is not int or not 1 <= minutes <= self.MAX_MINUTES:
            raise ValueError(f"minutes must be between 1 and {self.MAX_MINUTES}")
        frigate = getattr(self.processor, "frigate", None)
        url = frigate.live_url(camera) if frigate is not None else None
        if not url:
            raise ValueError("this camera has no Frigate restream")
        with self.lock:
            if self.running():
                raise RuntimeError("a native detector test is already running")
            self._reset()
            self.camera, self.fps = camera, fps
            self.started_at = time.time()
            self.ends_at = self.started_at + minutes * 60
            self.folder.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", camera)[:64]
            self.path = self.folder / f"native-{safe}-{stamp}.jsonl"
            self._prune()
            self.stop_event.clear()
            self.thread = threading.Thread(target=self._run, args=(url, minutes), daemon=True,
                                           name="faceid-native-test")
            self.thread.start()
        log.info("native detector test started on %s at %s fps for %d min (measurement only)", camera, fps, minutes)
        return self.status()

    def stop(self):
        self.stop_event.set()
        thread = self.thread
        if thread is not None:
            thread.join(timeout=5)
        return self.status()

    def _prune(self):
        files = sorted(self.folder.glob("native-*.jsonl"), key=lambda item: item.stat().st_mtime)
        for old in files[:max(0, len(files) - (self.KEEP_LOGS - 1))]:
            try:
                old.unlink()
            except OSError:
                pass

    def _write(self, handle, record_type, **fields):
        handle.write(json.dumps({"t": round(time.time(), 3), "type": record_type, **fields}) + "\n")

    def note_frigate_event(self, after, kind, retained):
        """Reference events (called for every Frigate event; returns at once when idle)."""
        if not self.running() or not isinstance(after, dict) or retained:
            return
        if after.get("camera") != self.camera or after.get("label") != "person":
            return
        event_id, start = after.get("id"), after.get("start_time")
        if not isinstance(event_id, str) or not isinstance(start, (int, float)):
            return
        with self.lock:
            new = event_id not in self.frigate
            self.frigate[event_id] = float(start)
            handle = getattr(self, "_handle", None)
            if handle is not None and new:
                self._write(handle, "frigate", kind=kind, id=event_id, camera=self.camera,
                            start_time=start, end_time=after.get("end_time"), box=after.get("box"))

    def note_live_faces(self, camera, faces, record):
        """Detections from the live recognition while the test's own detection is paused."""
        try:
            if camera != self.camera or not self.running() or not isinstance(record, dict):
                return
            with self.lock:
                handle = getattr(self, "_handle", None)
                if handle is None:
                    return
                self.live_frames += 1
                if faces:
                    self._face(handle, list(faces), record, None, source="live")
        except Exception:  # measurement must never disturb recognition
            log.debug("native detector test: live detection not recorded", exc_info=True)

    def achieved_fps(self):
        if self.run_started is None:
            return None
        active = time.monotonic() - self.run_started - self.paused_seconds
        return round(self.frames / active, 2) if active >= 1 else None

    def _busy(self):
        pool = getattr(getattr(self.processor, "frigate", None), "live_frames", None)
        if pool is not None and pool.observation_sources:
            return True
        activity = getattr(self.engine, "live_activity", None)
        try:
            return bool(activity()["active"]) if callable(activity) else False
        except Exception:
            return False

    def _run(self, url, minutes):
        name_os_thread_exact(self.THREAD_NAME)
        token = _CAMERA.set(NATIVE_TAG)
        pool = getattr(getattr(self.processor, "frigate", None), "live_frames", None)
        interval = 1.0 / self.fps
        window, window_start = [], time.time()
        last_sequence = None
        try:
            with open(self.path, "a", buffering=1, encoding="utf-8") as handle:
                with self.lock:
                    self._handle = handle
                    self._write(handle, "start", camera=self.camera, fps=self.fps, minutes=minutes,
                                backend=getattr(self.engine, "active_backend", None),
                                device=getattr(self.engine, "native_device", None), source="frigate_restream")
                next_at = self.run_started = time.monotonic()
                while not self.stop_event.is_set() and time.time() < self.ends_at:
                    now = time.monotonic()
                    if now < next_at:
                        self.stop_event.wait(next_at - now)
                        continue
                    next_at = max(next_at + interval, now)
                    if self._busy():
                        self.paused_seconds += interval
                        continue
                    reader = pool.acquire_calibration(self.camera, url) if pool is not None else None
                    record = reader.frame_record() if reader is not None else None
                    if record is None or record.get("sequence") == last_sequence:
                        continue
                    last_sequence = record.get("sequence")
                    started = time.perf_counter()
                    try:
                        with self.engine.background_work(timeout=.25):
                            faces = self.engine.detect_faces(record["image"])
                    except TimeoutError:
                        self.yielded += 1
                        continue
                    det_ms = (time.perf_counter() - started) * 1000
                    self.frames += 1
                    self.det_ms.append(det_ms)
                    window.append(det_ms)
                    if faces:
                        with self.lock:
                            self._face(handle, faces, record, det_ms)
                    if time.time() - window_start >= 10 and window:
                        ordered = sorted(window)
                        seconds = time.time() - window_start
                        with self.lock:
                            self._write(handle, "window", fps=self.fps, frames=len(window),
                                        seconds=round(seconds, 1), achieved_fps=round(len(window) / seconds, 2),
                                        det_ms_mean=round(sum(window) / len(window), 1),
                                        det_ms_p95=round(ordered[max(0, int(len(ordered) * .95) - 1)], 1),
                                        paused_seconds=round(self.paused_seconds, 1), yielded=self.yielded,
                                        live_frames=self.live_frames)
                        window, window_start = [], time.time()
                self.finish_reason = "stopped" if self.stop_event.is_set() else "time_up"
                with self.lock:
                    self._write(handle, "end", reason=self.finish_reason, summary=self._summary())
                    self._handle = None
        except Exception as exc:  # measurement must never take FaceID down
            self.error = type(exc).__name__
            self.finish_reason = "error"
            log.exception("native detector test failed")
        finally:
            _CAMERA.reset(token)
            log.info("native detector test ended (%s)", self.finish_reason)

    def _face(self, handle, faces, record, det_ms, source="test"):
        """One face record; call with the lock held. Times are frame arrival, not detection end."""
        best = max(faces, key=lambda face: float(face.det_score))
        x1, y1, x2, y2 = (float(value) for value in best.bbox)
        lag = max(0.0, time.monotonic() - record["arrived"])
        seen = time.time() - lag
        self.face_frames += 1
        if self.sightings and seen - self.sightings[-1][1] <= self.MATCH_SECONDS:
            self.sightings[-1][1] = max(self.sightings[-1][1], seen)
        else:
            self.sightings.append([seen, seen, None])
        image = record.get("image")
        shape = getattr(image, "shape", None)
        self._write(handle, "face", fps=self.fps, source=source, faces=len(faces),
                    score=round(float(best.det_score), 3), face_px=round(min(x2 - x1, y2 - y1)),
                    box=[round(x1), round(y1), round(x2), round(y2)],
                    frame=[int(shape[1]), int(shape[0])] if shape is not None and len(shape) >= 2 else None,
                    seen=round(seen, 3), det_ms=round(det_ms, 1) if det_ms is not None else None,
                    lag_ms=round(lag * 1000))

    def _summary(self):
        """Sightings matched to Frigate events (within 10 s); call with the lock held."""
        leads, unmatched = [], 0
        used = set()
        for sighting in self.sightings:
            first = sighting[0]
            best = None
            for event_id, start in self.frigate.items():
                if event_id in used or abs(start - first) > self.MATCH_SECONDS + (sighting[1] - first):
                    continue
                if start - self.MATCH_SECONDS <= sighting[1] and first - self.MATCH_SECONDS <= start:
                    if best is None or abs(start - first) < abs(self.frigate[best] - first):
                        best = event_id
            if best is None:
                unmatched += 1
            else:
                used.add(best)
                leads.append(round(self.frigate[best] - first, 2))
        ordered = sorted(self.det_ms)
        return {
            "frames": self.frames, "face_frames": self.face_frames,
            "sightings": len(self.sightings), "frigate_events": len(self.frigate),
            "matched": len(leads), "faces_without_frigate_event": unmatched,
            "frigate_events_without_face": len(self.frigate) - len(used),
            "face_before_frigate_seconds_median": sorted(leads)[len(leads) // 2] if leads else None,
            "det_ms_p50": round(ordered[len(ordered) // 2], 1) if ordered else None,
            "det_ms_p95": round(ordered[max(0, int(len(ordered) * .95) - 1)], 1) if ordered else None,
            "paused_seconds": round(self.paused_seconds, 1), "yielded": self.yielded,
            "requested_fps": self.fps, "achieved_fps": self.achieved_fps(), "live_frames": self.live_frames,
            # While running, the tested camera's video stays open (faster passes) and the preview slot is held.
            "keeps_video_open": True,
        }

    def status(self):
        with self.lock:
            return {"running": self.running(), "camera": self.camera, "fps": self.fps,
                    "started_at": self.started_at, "ends_at": self.ends_at,
                    "finish_reason": self.finish_reason, "error": self.error,
                    "log_available": bool(self.path and self.path.exists()),
                    "rates": list(self.RATES), "max_minutes": self.MAX_MINUTES,
                    "summary": self._summary()}

    def log_file(self):
        return self.path if self.path and self.path.exists() else None


def name_os_thread_exact(name):
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(15, name[:15].encode(), 0, 0, 0)
    except Exception:
        pass


# ---------- API ----------

def register(app, processor, engine, data_dir: Path):
    from fastapi import Depends, HTTPException
    from fastapi.responses import FileResponse
    from .access1_admin import require_setup_admin

    admin = [Depends(require_setup_admin)]
    native = NativeDetectorTest(processor, engine, data_dir)
    monitor = ResourceMonitor(processor, native)
    processor.native_detector_test = native
    instrument_processor(engine, getattr(processor, "liveness", None))

    @app.get("/api/resources")
    def resources_view():
        return monitor.snapshot()

    @app.get("/api/ui/preferences")
    def ui_preferences():
        return read_preferences(data_dir)

    @app.post("/api/ui/preferences", dependencies=admin)
    def ui_preferences_save(body: dict):
        try:
            return write_preferences(data_dir, body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/cameras/{camera}/keep-open", dependencies=admin)
    def keep_open_save(camera: str, body: dict):
        """6.9.9: keep this camera's video connected between events (one decoder runs continuously)."""
        profiles = getattr(processor, "camera_profiles", None)
        if profiles is None:
            raise HTTPException(503, "Camera profiles are unavailable")
        frigate = getattr(processor, "frigate", None)
        known = set(profiles.all())
        try:
            known |= set(((frigate.config() if frigate is not None else None) or {}).get("cameras") or {})
        except Exception:
            pass
        if camera not in known:
            raise HTTPException(404, "Unknown camera")
        try:
            profile = profiles.set_keep_open(camera, body.get("enabled"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        keeper = getattr(processor, "keep_open", None)
        if keeper is not None:
            keeper.sync()
        log.info("keep-open %s for %s", "on" if profile["keep_open"] else "off", camera)
        return {"camera": camera, "keep_open": profile["keep_open"]}

    @app.get("/api/resources/native-test")
    def native_status():
        return native.status()

    @app.post("/api/resources/native-test", dependencies=admin)
    def native_start(body: dict):
        camera, fps, minutes = body.get("camera"), body.get("fps"), body.get("minutes")
        if not isinstance(camera, str) or not camera:
            raise HTTPException(400, "camera is required")
        try:
            return native.start(camera, fps, minutes)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.post("/api/resources/native-test/stop", dependencies=admin)
    def native_stop():
        return native.stop()

    @app.get("/api/resources/native-test/log")
    def native_log():
        path = native.log_file()
        if path is None:
            raise HTTPException(404, "No native detector test log")
        return FileResponse(path, media_type="application/x-ndjson", filename=path.name)

    return monitor, native

def current_camera():
    """6.12.1: the camera tag of the running work (None outside a tagged worker)."""
    return _CAMERA.get()
