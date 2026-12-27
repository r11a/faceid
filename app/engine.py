"""InsightFace-Wrapper: SCRFD-Detection + ArcFace-Embeddings (buffalo_l — dieselben Modelle wie Immich)."""
import gc
import itertools
import threading
import logging
import time
from contextlib import contextmanager, nullcontext
from collections import defaultdict, deque
from copy import deepcopy
from hashlib import file_digest
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from .resources import current_camera

log = logging.getLogger("faceid.engine")


def _model_sha256(model_file):
    try:
        with Path(model_file).open("rb") as weights:
            return file_digest(weights, "sha256").hexdigest()
    except OSError:
        return None


def _copy_detections(faces):
    # InsightFace Face is a dict subclass with mirrored attributes. Its
    # constructor rebuilds both views without invoking pickle state hooks.
    return [type(face)(deepcopy(dict(face))) if isinstance(face, dict) else deepcopy(face)
            for face in faces]


# 6.12.1: the order of the shared model queue. Recognition first (arrival order across
# cameras), FaceID's own wake-up checks next, background work in live gaps, shadow last.
RECOGNITION, WAKEUP, BACKGROUND, SHADOW = "recognition", "wakeup", "background", "shadow"
CONFIRMATION = "confirmation"
CONFIRMATION_LEAD = 0.18  # queued recognition joins the same FIFO after this wait
EMBED_HANDOFF = 0.03      # bounded grace for a detected face to reach embedding
_RANK = {CONFIRMATION: -1, RECOGNITION: 0, WAKEUP: 1, BACKGROUND: 2, SHADOW: 3}
WAKEUP_MAX_WAIT = 0.3   # a wake-up check yields to recognition for at most this long (a target:
                        # an inference that is already running is never interrupted)
SHADOW_MAX_WAIT = 0.15  # a shadow measurement is skipped when the queue stays busy this long
_clock = time.perf_counter   # waits, overlaps and the wake-up limit: fine-grained on every OS


def _percentile(samples, q):
    return round(float(np.percentile(samples, q)), 1) if samples else None


# 7.10.1: seconds after which a call counts as stuck (a live call takes under one second, a
# picture with many faces several; a device change compiles models) and when a device is tried again.
CALL_LIMIT, PICTURE_LIMIT = 15, 30
DEVICE_CHANGE_LIMIT = 180
RETURN_AFTER, RETURN_AGAIN = 300, 86400


class SchedulerStats:
    """6.12.1: per camera and class, model calls, waiting and compute time, and what held the
    engine while they waited. Diagnostics only; bounded in size."""
    MAX_ROWS = 64
    MAX_LABELS = 16

    def __init__(self):
        self._lock = threading.Lock()
        self._rows = {}

    def _row(self, camera, kind):
        row = self._rows.get((camera, kind))
        if row is None and len(self._rows) < self.MAX_ROWS:
            row = self._rows[(camera, kind)] = {"calls": 0, "skipped": 0, "wait": deque(maxlen=256),
                                                "compute": deque(maxlen=256), "blocked": defaultdict(float)}
        return row

    def record(self, camera, kind, wait_ms, compute_ms, blocked):
        with self._lock:
            row = self._row(camera, kind)
            if row is None:
                return
            row["calls"] += 1
            row["wait"].append(wait_ms)
            row["compute"].append(compute_ms)
            for label, ms in blocked.items():
                if label in row["blocked"] or len(row["blocked"]) < self.MAX_LABELS:
                    row["blocked"][label] += ms

    def skip(self, camera, kind):
        with self._lock:
            row = self._row(camera, kind)
            if row is not None:
                row["skipped"] += 1

    def report(self):
        with self._lock:
            rows = {key: (row["calls"], row["skipped"], list(row["wait"]), list(row["compute"]),
                          dict(row["blocked"])) for key, row in self._rows.items()}
        result = {}
        for (camera, kind), (calls, skipped, wait, compute, blocked) in sorted(rows.items()):
            result.setdefault(camera, {})[kind] = {
                "calls": calls, "skipped": skipped,
                "wait_p50_ms": _percentile(wait, 50), "wait_p95_ms": _percentile(wait, 95),
                "compute_p50_ms": _percentile(compute, 50), "compute_p95_ms": _percentile(compute, 95),
                "blocked_by_ms": {label: round(ms, 1) for label, ms in
                                  sorted(blocked.items(), key=lambda item: -item[1])[:4]}}
        return result


class _NamedEntry:
    """`with lock("detect"):` names the call in the scheduler statistics."""
    __slots__ = ("lock", "call")

    def __init__(self, lock, call):
        self.lock, self.call = lock, call

    def __enter__(self):
        self.lock._acquire(self.call)
        return self.lock

    def __exit__(self, *args):
        self.lock._release(failed=args[0] is not None)


class InferenceLock:
    """Serialize model access by default. On validated GPU sessions allow a single
    detect/embed pair on independent cameras. Queued live frames precede clip work, and since
    6.12.1 recognition precedes FaceID's own wake-up checks, which never yield longer than
    WAKEUP_MAX_WAIT; shadow measurements come last and are skipped when the queue is busy."""
    def __init__(self, *, wakeup_max_wait=WAKEUP_MAX_WAIT):
        self._condition = threading.Condition()
        self._busy = False
        self._live_waiters = 0          # recognition and wake-up waiters (keep background out)
        self._live_reservations = 0
        self._live_io = 0
        self._busy_live = False
        self._last_live_activity = time.monotonic()
        self._local = threading.local()
        self._wakeup_max_wait = wakeup_max_wait
        self._handoff = None
        self._tickets = itertools.count()
        self._queue = {}                # ticket -> waiter
        self._holders = []
        self._overlap = False
        self._pairs = 0
        self.stats = SchedulerStats()

    def __call__(self, call):
        return _NamedEntry(self, call)

    def __enter__(self):
        self._acquire(None)
        return self

    def __exit__(self, *args):
        self._release()

    def _kind(self):
        kind = getattr(self._local, "kind", None)
        if kind is not None:
            return kind
        return BACKGROUND if getattr(self._local, "background", False) else RECOGNITION

    def _next(self, now):
        """The waiter that may take the engine now (None: nobody yet)."""
        if not self._queue or (self._busy and not self._overlap):
            return None
        # Preserve all priority/fairness rules. Never pass a blocked head of
        # queue or chain a second pair while one of the first two is running.
        ticket = self._priority(now)
        if ticket is None or not self._busy:
            return ticket
        holder = self._holders[0]
        waiter = self._queue[ticket]
        if (not holder.get('paired') and holder.get('lane') and waiter.get('lane')
                and holder['lane'] != waiter['lane'] and holder['camera'] != waiter['camera']):
            return ticket
        return None

    def _priority(self, now):
        if self._handoff and now < self._handoff[1]:
            # The detector and its own first embedding request share a turn.
            return next((ticket for ticket, waiter in self._queue.items()
                         if waiter.get('pair') is self._handoff[0]), None)
        # A live camera about to lose continuity may advance by one turn.
        # Never chain that exception or a handoff past the same live waiter.
        deferred = any(w.get('deferred') for w in self._queue.values())
        if not deferred:
            urgent = [(w['urgent_at'], t) for t, w in self._queue.items()
                      if w.get('urgent_at') is not None and now >= w['urgent_at']]
            if urgent:
                return min(urgent)[1]
            # A qualifying sample gets one follow-up ahead of routine scans,
            # after continuity deadlines. Never chain past a deferred waiter.
            pending = [t for t, w in self._queue.items() if w.get('pending')]
            if pending:
                # Preserve in-flight embeddings. A subject-bound entry vote
                # wins a tie before a routine follow-up, never a due
                # deadline, handoff or previously deferred camera.
                def due(t):
                    w = self._queue[t]
                    deadline = w.get('urgent_at')
                    return (w.get('speculative', False), w.get('pair') is None,
                            not w.get('entry', False), deadline if deadline is not None else float('inf'), t)
                return min(pending, key=due)
        best = None
        for ticket, waiter in self._queue.items():
            rank = _RANK[waiter["kind"]]
            age = now - waiter["arrived"]
            if waiter["kind"] == WAKEUP and age >= self._wakeup_max_wait:
                rank = -2               # preserve the wake-up fairness bound
            elif waiter["kind"] == RECOGNITION and age >= CONFIRMATION_LEAD:
                rank = _RANK[CONFIRMATION]
            # A motion probe can only break ties between ordinary wakeups.
            # Preserve live reservations, the wait cap and deferred FIFO.
            motion = rank == _RANK[WAKEUP] and not deferred and waiter.get('motion', False)
            if best is None or (rank, not motion, ticket) < best:
                best = (rank, not motion, ticket)
        rank, _, ticket = best
        # Give the deferred slot to an actual deferred vote first. No new
        # request may jump the queue and overdue scans keep their priority.
        selected = self._queue[ticket]
        if selected.get('deferred') and selected.get('speculative'):
            ticket = next((t for t, w in self._queue.items() if w.get('deferred')
                           and w.get('pending') and not w.get('speculative')), ticket)
        kind = self._queue[ticket]["kind"]
        if kind == WAKEUP and rank >= 0 and self._live_reservations:
            return None                 # a recognition sample is between its model calls
        if kind in (BACKGROUND, SHADOW) and (self._live_waiters or self._live_reservations or self._live_io):
            return None
        return ticket

    def _acquire(self, call):
        kind = self._kind()
        live = kind in (RECOGNITION, CONFIRMATION, WAKEUP)
        label = getattr(self._local, "operation", None) or ((call or "model") if kind in (RECOGNITION, CONFIRMATION) else kind)
        camera = current_camera() or "-"
        deadline = getattr(self._local, "deadline", None) if kind in (BACKGROUND, SHADOW) else None
        with self._condition:
            arrived = _clock()
            ticket = next(self._tickets)
            waiter = self._queue[ticket] = {"kind": kind, "arrived": arrived, "blocked": {}}
            # Only explicitly tagged, independent camera work qualifies. Mixed
            # calls (faces), PAD, anchors, diagnostics and clips stay exclusive.
            if (self._overlap and live and camera != "-" and call in ("detect", "embed")
                    and not getattr(self._local, "operation", None)
                    and not getattr(self._local, "background", False)):
                waiter.update(lane=call, camera=camera)
            if call == 'detect' and kind == WAKEUP:
                waiter['motion'] = getattr(self._local, 'motion', False)
            if call in ('detect', 'embed') and kind == CONFIRMATION:
                waiter['pending'] = getattr(self._local, 'pending', False)
                waiter['entry'] = getattr(self._local, 'entry', False)
            if call == 'detect' and kind == CONFIRMATION:
                waiter['urgent_at'] = getattr(self._local, 'urgent_at', None)
            if call == 'embed' and kind == CONFIRMATION:
                waiter['pair'] = getattr(self._local, 'trial', None)
                waiter['speculative'] = getattr(self._local, 'speculative', False)
            if live:
                self._live_waiters += 1
                self._last_live_activity = time.monotonic()
                self._condition.notify_all()
            admitted = False
            try:
                while True:
                    now = _clock()
                    timeout = None
                    if kind == WAKEUP and now < arrived + self._wakeup_max_wait:
                        timeout = arrived + self._wakeup_max_wait - now
                    if self._handoff and self._handoff[1] > now:
                        left = self._handoff[1] - now
                        timeout = left if timeout is None else min(timeout, left)
                    if deadline is not None:   # set with time.monotonic() by its context manager
                        left = deadline - time.monotonic()
                        if left <= 0:
                            if kind == SHADOW:
                                self.stats.skip(camera, SHADOW)
                            raise TimeoutError("background_inference_busy" if kind == BACKGROUND
                                               else "shadow_inference_busy")
                        timeout = left if timeout is None else min(timeout, left)
                    if self._next(now) == ticket:
                        break
                    self._condition.wait(timeout)
                admitted = True
                urgent = waiter.get('urgent_at') is not None and now >= waiter['urgent_at']
                if waiter.get('pending') and call == 'embed':
                    for other in self._queue.values():
                        if other['kind'] in (WAKEUP, RECOGNITION, CONFIRMATION):
                            other['deferred'] = True
                self._handoff = None
                if self._holders:
                    self._charge_waiters(now)
                self._busy = True
                self._busy_live = live
                waited = (now - arrived) * 1000
                blocked = dict(waiter["blocked"])
                gap = waited - sum(blocked.values())
                if gap >= 1:            # the engine was free but this call yielded its turn
                    blocked["yielded"] = gap
                holder = {"label": f"{label}@{camera}", "call": call, "camera": camera, "kind": kind,
                          "lane": waiter.get("lane"), "started": now, "waited": waited, "blocked": blocked}
                if self._holders:
                    self._holders[0]["paired"] = holder["paired"] = True
                    self._pairs += 1
                self._holders.append(holder)
                # Charge the deferral at release, once for the whole turn.
                # Charging an urgent detect here used to block its own embed.
                holder['followup'] = call == 'detect' and (waiter.get('pending', False) or urgent)
                if waiter.get('motion'):
                    holder['motion_ticket'] = ticket
                self._local.holder = holder
            finally:
                self._queue.pop(ticket, None)
                if live:
                    self._live_waiters -= 1
                if not admitted or (self._overlap and waiter.get("lane")):
                    self._condition.notify_all()
        return self

    def _charge_waiters(self, now):
        # Count each interval once even when two calls overlap. Prefer the
        # actual model which this waiter needs, then the first active holder.
        for waiter in self._queue.values():
            holder = next((h for h in self._holders if h["lane"] == waiter.get("lane")), self._holders[0])
            duration = now - max(waiter["arrived"], holder["started"], waiter.get("charged", 0))
            if duration > 0:
                blocked = waiter["blocked"]
                blocked[holder["label"]] = blocked.get(holder["label"], 0.0) + duration * 1000
            waiter["charged"] = now

    def drain_on_failure(self):
        """One failing holder owns recovery. Do not swap a session still in use."""
        with self._condition:
            owner = getattr(self._local, "holder", None)
            if owner and owner.get("cancelled"):
                return False  # both calls failed; let the first one recover
            self._overlap = False
            if owner:
                owner["changing"] = True
            for other in self._holders:
                if other is not owner:
                    other["cancelled"] = True
            self._condition.notify_all()
            while any(other is not owner for other in self._holders):
                self._condition.wait()
            return True

    def running(self):
        """7.10.1: ((name, start), longest plausible seconds) of the calls that hold the engine."""
        with self._condition:
            return [((holder["label"], holder["started"]),
                     DEVICE_CHANGE_LIMIT if holder.get("changing")
                     else CALL_LIMIT if holder["call"] in ("detect", "embed", "liveness") else PICTURE_LIMIT)
                    for holder in self._holders]

    def _release(self, *, failed=False):
        with self._condition:
            holder, now = self._local.holder, _clock()
            self._charge_waiters(now)
            self._holders.remove(holder)
            self._local.holder = None
            if not failed and not holder.get("cancelled") and (holder.get('handoff') or holder.get('followup')):
                # Never defer a live waiter behind two paired turns. A missed
                # handoff expires even if preprocessing or audit I/O stalls.
                live = [w for w in self._queue.values() if w['kind'] in (RECOGNITION, CONFIRMATION, WAKEUP)]
                if not any(w.get('deferred') for w in live) and (
                        holder.get('followup') or not any(w.get('pending') for w in live)):
                    for waiter in live:
                        waiter['deferred'] = True
                    if holder.get('handoff'):
                        self._handoff = (holder['handoff'], now + EMBED_HANDOFF)
            if 'motion_ticket' in holder:
                for ticket, waiter in self._queue.items():
                    if ticket < holder['motion_ticket'] and waiter['kind'] == WAKEUP:
                        waiter['deferred'] = True
            if self._busy_live:
                self._last_live_activity = time.monotonic()
            self._busy_live = self._busy = bool(self._holders)  # a remaining pair member is always live
            self._condition.notify_all()
        self.stats.record(holder["camera"], holder["kind"], holder["waited"],
                          (now - holder["started"]) * 1000, holder["blocked"])
        if not failed and holder.get("cancelled"):
            raise RuntimeError("inference_backend_changed")

    @contextmanager
    def local_gpu_work(self, *, continuity_in=None, pending=False, motion=False, entry=False):
        """Prefer a pending identity sample, never hold the mutex over tracking or I/O."""
        token = object()
        self._local.trial = token
        self._local.motion = motion
        self._local.entry = entry and pending
        self._local.pending = pending
        self._local.urgent_at = None if continuity_in is None else _clock() + continuity_in
        try:
            with self._work_as(CONFIRMATION):
                yield
        finally:
            self._local.trial = None
            self._local.motion = False
            self._local.entry = False
            self._local.pending = False
            self._local.speculative = False
            self._local.urgent_at = None
            with self._condition:
                if self._handoff and self._handoff[0] is token:
                    self._handoff = None
                    self._condition.notify_all()

    def prefer_local_embedding(self):
        # Same bounded queue priority and fairness checks as a follow-up.
        # Applies only inside this local GPU turn, with no priority escalation
        # for Frigate, archival work, CPU inference or other threads.
        if getattr(self._local, 'trial', None) is not None and self._kind() == CONFIRMATION:
            if not self._local.pending:
                self._local.speculative = True
                self._local.pending = True

    def expect_embedding(self):
        # Only called by the detector while it owns the engine.
        token = getattr(self._local, 'trial', None)
        if token is not None:
            self._local.holder['handoff'] = token

    def top_blocker(self):
        """What held the engine longest while this thread's current call waited ('none' if nothing)."""
        holder = getattr(self._local, "holder", None)
        if not holder or not holder["blocked"]:
            return "none"
        label = max(holder["blocked"].items(), key=lambda item: item[1])[0]
        return label.split("@", 1)[0]

    @contextmanager
    def _work_as(self, kind, deadline=None):
        previous = getattr(self._local, "kind", None), getattr(self._local, "deadline", None)
        self._local.kind, self._local.deadline = kind, deadline
        try:
            yield
        finally:
            self._local.kind, self._local.deadline = previous

    def wakeup_work(self, *, shadow=False):
        """6.12.1: FaceID's own wake-up checks, after recognition; shadow measurements last."""
        if shadow:
            return self._work_as(SHADOW, time.monotonic() + SHADOW_MAX_WAIT)
        return self._work_as(WAKEUP)

    @contextmanager
    def operation(self, name):
        """Name this thread's model calls in the statistics (e.g. 'anchor')."""
        previous = getattr(self._local, "operation", None)
        self._local.operation = name
        try:
            yield
        finally:
            self._local.operation = previous

    def report(self):
        with self._condition:
            overlap = {"enabled": self._overlap, "pairs": self._pairs,
                       "active": len(self._holders) == 2}
        return {"wakeup_max_wait_ms": round(self._wakeup_max_wait * 1000),
                "shadow_max_wait_ms": round(SHADOW_MAX_WAIT * 1000),
                "overlap": overlap,
                "cameras": self.stats.report()}

    @contextmanager
    def live_work(self):
        # Reserve priority across the gaps between a live frame's model calls.
        # This does not hold the inference mutex during HTTP or audit I/O.
        with self._condition:
            self._live_reservations += 1
            self._local.reservations = getattr(self._local, "reservations", 0) + 1
            self._last_live_activity = time.monotonic()
        try:
            yield
        finally:
            with self._condition:
                self._live_reservations -= 1
                self._local.reservations -= 1
                self._last_live_activity = time.monotonic()
                self._condition.notify_all()

    @contextmanager
    def live_io(self):
        """While a camera waits for network I/O, let live scans use the
        accelerator. Other cameras keep their reservations. Clips still wait."""
        held = getattr(self._local, "reservations", 0)
        if not held:
            yield
            return
        with self._condition:
            self._live_reservations -= held
            self._live_io += held
            self._local.reservations = 0
            self._condition.notify_all()
        try:
            yield
        finally:
            with self._condition:
                self._live_reservations += held
                self._live_io -= held
                self._local.reservations = held
                self._condition.notify_all()

    def live_activity(self):
        """Foreground demand only; background indexing cannot keep itself busy."""
        with self._condition:
            return {"active": bool(self._busy_live or self._live_waiters or self._live_reservations or self._live_io),
                    "last_activity_monotonic": self._last_live_activity}

    @contextmanager
    def background_work(self, *, timeout=None):
        previous = getattr(self._local, "background", False)
        previous_deadline = getattr(self._local, "deadline", None)
        self._local.background = True
        self._local.deadline = time.monotonic()+timeout if timeout is not None else previous_deadline
        try:
            yield
        finally:
            self._local.background = previous
            self._local.deadline = previous_deadline


class FaceEngine:
    supports_embedding_timing = True
    AROUND_FACES = 2.6        # 7.6.7: side of the square searched around a followed face, in face sizes
    _around_detector = None   # set while OpenVINO runs; without it the whole picture is searched
    _liveness_started = None  # 7.10.1: the liveness call that runs now
    _home = None              # 7.10.1: (device, precision, fallback reason) FaceID started with
    _return_at = None         # when to try that device again after a fault (monotonic)
    _last_return = -float("inf")
    _return_started = None    # compilation and validation only, never waiting for an idle camera
    _home_overlap = False     # restore only a mode that passed the startup probe

    @property
    def supports_region_selection(self):
        return self._around_detector is not None

    def __init__(self, det_size: int = 640, providers=None, backend: str = "auto",
                 cpu_threads: int | None = None, cpu_allow_spinning: bool | None = None, native_cache_dir=None, gpu_precision: str = "f16",
                 gpu_overlap: bool = True):
        from . import ENTRY8
        if ENTRY8:
            raise RuntimeError("Legacy face models are unavailable in this image")
        from insightface.app import FaceAnalysis
        import onnxruntime as ort

        available = ort.get_available_providers()
        from .hardware import auto_cpu_threads, cpu_budget
        from .native_openvino import NATIVE_BACKENDS, discover_devices
        automatic = backend == "auto" and providers is None
        self.cpu_budget = cpu_budget()
        self.openvino_devices = []
        self.fallback_reason = None
        if cpu_threads is None:
            cpu_threads = auto_cpu_threads(self.cpu_budget) if automatic else 0
        if cpu_allow_spinning is None:
            cpu_allow_spinning = not automatic
        native_devices = NATIVE_BACKENDS.get(backend) if providers is None else None
        providers = providers or self.providers_for_backend("cpu" if native_devices else backend, available)
        self.backend_generation = 0
        self.native_device = None
        self.native_precision = None
        if gpu_precision not in ("f16", "f32"):
            raise ValueError("gpu_precision must be f16 or f32")
        self.gpu_precision = gpu_precision
        self.backend = backend
        self.providers = providers
        self.available_providers = available

        if type(cpu_threads) is not int or not 0 <= cpu_threads <= 16:
            raise ValueError("cpu_threads must be an integer from 0 to 16")
        if type(cpu_allow_spinning) is not bool:
            raise ValueError("cpu_allow_spinning must be boolean")
        self.cpu_threads = cpu_threads
        self.cpu_allow_spinning = cpu_allow_spinning

        def load_analysis(selected):
            session_kwargs = {}
            self.cpu_tuning_applied = selected == ["CPUExecutionProvider"] and (cpu_threads != 0 or not cpu_allow_spinning)
            if self.cpu_tuning_applied:
                options = ort.SessionOptions()
                options.intra_op_num_threads = cpu_threads
                options.add_session_config_entry("session.intra_op.allow_spinning", "1" if cpu_allow_spinning else "0")
                options.add_session_config_entry("session.inter_op.allow_spinning", "1" if cpu_allow_spinning else "0")
                session_kwargs["sess_options"] = options
            self._onnx_reload = (list(selected), dict(session_kwargs))
            analysis = FaceAnalysis(name="buffalo_l", providers=selected,
                                    allowed_modules=["detection", "recognition"], addons=[], **session_kwargs)
            analysis.prepare(ctx_id=0, det_size=(det_size, det_size))
            return analysis

        started = time.perf_counter()
        if automatic and providers != ["CPUExecutionProvider"]:
            try:
                self.app = load_analysis(providers)
                if all(model.session.get_providers() == ["CPUExecutionProvider"]
                       for model in self.app.models.values()):
                    self.fallback_reason = "ort_accelerator_unavailable"
                    del self.app  # Release CPU-only sessions before applying the CPU budget.
            except Exception as error:
                self.fallback_reason = "ort_accelerator_setup_failed"
                log.warning("ORT accelerator initialization failed (%s)", type(error).__name__)
            if self.fallback_reason:
                self.providers = providers = ["CPUExecutionProvider"]
                self.app = load_analysis(providers)
        else:
            self.app = load_analysis(providers)
        if automatic and providers == ["CPUExecutionProvider"]:
            self.openvino_devices, discovery_error = discover_devices()
            self.fallback_reason = self.fallback_reason or discovery_error
            gpus = [device for device in self.openvino_devices if device.split(".")[0] == "GPU"]
            cpus = [device for device in self.openvino_devices if device.split(".")[0] == "CPU"]
            native_devices = (*gpus, *cpus)
            if not gpus and not self.fallback_reason:
                self.fallback_reason = "openvino_gpu_unavailable" if cpus else "openvino_no_supported_devices"
        self._native_cpu_devices = tuple(device for device in (native_devices or ()) if device.split(".")[0] == "CPU")
        self.det_size = det_size
        self.runtime = {}
        for package in ("insightface", "onnxruntime", "openvino"):
            try:
                self.runtime[package] = version(package)
            except PackageNotFoundError:
                self.runtime[package] = None
        self.models = {
            task: {
                "file": Path(model.model_file).name,
                "sha256": _model_sha256(model.model_file),
                "providers": model.session.get_providers(),
            }
            for task, model in self.app.models.items()
        }
        self._init_scheduler()
        if native_devices:
            self._native_originals = {task: model.session for task, model in self.app.models.items()}
            detector = self.app.models["detection"]
            if hasattr(detector, "static_shape_sessions"):
                self._native_detector_static_shapes = detector.static_shape_sessions
            self._native_cache_dir = native_cache_dir or "/data/model-cache/openvino"
            self._select_native(native_devices)
            if self.native_device is not None:
                self._release_onnx_copies()
                self._home = (self._native_requested, self.gpu_precision, self.fallback_reason)
                if gpu_overlap and self.native_precision == "f16" and self.native_device.startswith("GPU"):
                    from .native_openvino import prepare_overlap
                    self._lock._overlap = prepare_overlap(self.app.models, self._around_detector)
                    self._home_overlap = self._lock._overlap
                    log.info("OpenVINO cross-camera detection/embedding overlap enabled=%s", self._lock._overlap)
        if self.native_device is None:
            self._prepare_embedding()
        self.startup_seconds = time.perf_counter() - started
        log.info("Recognition backend requested=%s active=%s providers=%s fallback=%s startup=%.2fs",
                 backend, self.active_backend, self.providers, self.fallback_reason, self.startup_seconds)

    def _init_scheduler(self):
        # onnxruntime-Sessions sind nicht garantiert threadsafe bei parallelem run()
        self._lock = InferenceLock()
        self._liveness_lock = threading.Lock()
        self._metrics_lock = threading.Lock()
        self._inference_ms = deque(maxlen=256)
        self._inference_calls = 0
        self._inference_failures = 0
        self._embedding_wait_ms = deque(maxlen=256)
        self._embedding_compute_ms = deque(maxlen=256)
        self._embedding_failures = 0
        self._embedding_calls = 0
        self._detection_wait_ms = deque(maxlen=256)
        self._detection_compute_ms = deque(maxlen=256)
        self._detection_calls = 0
        self._detection_failures = 0
        self._stream_frame_requests = 0
        self._stream_frame_unavailable = 0
        self._stream_frame_rejected = 0
        self._stream_detection_reused = 0
        self.embedding_warmup = {"state": "not_started", "elapsed_ms": None}

    def _select_native(self, devices, *, precision=None):
        from .native_openvino import prepare_sessions

        for device in devices:
            try:
                sessions, setup_ms, warm_ms = prepare_sessions(
                    self.app.models, device, self.det_size, self._native_cache_dir,
                    cpu_threads=self.cpu_threads, precision=precision or self.gpu_precision)
            except Exception as error:
                self.fallback_reason = f"openvino_{device.split('.')[0].lower()}_setup_failed"
                log.warning("Native OpenVINO %s startup failed (%s)", device, type(error).__name__)
                continue
            self._use_native(device, sessions, warm_ms)
            self._prepare_around(device, precision or self.gpu_precision)
            log.info("Native OpenVINO selected device=%s precision=%s setup_ms=%s warmup_ms=%s around_face=%s",
                     self.native_device, self.native_precision, setup_ms, warm_ms,
                     self._around_detector is not None)
            return
        log.warning("Using ONNX Runtime CPU after native OpenVINO setup failed")

    def _use_native(self, device, sessions, warm_ms):
        from .native_openvino import PROVIDER

        self.native_device = sessions["detection"].device
        self._native_requested = device
        self.native_precision = getattr(sessions["detection"], "precision", "f32")
        self.providers = [PROVIDER]
        if hasattr(self, "_native_detector_static_shapes"):
            # SCRFD would otherwise derive an ORT session for the input
            # resolution. The native session is already compiled for it.
            self.app.models["detection"].static_shape_sessions = False
        for task, session in sessions.items():
            self.app.models[task].session = session
            self.models[task]["providers"] = [PROVIDER]
            session.on_failure = self._native_failed
        self.embedding_warmup = {"state": "ready", "elapsed_ms": warm_ms}

    def _prepare_around(self, device, precision):
        self._around_detector = None
        self._around_detector = self._compile_around(device, precision)

    def _compile_around(self, device, precision):
        from .native_openvino import AROUND_SIZE, prepare_around

        if self.det_size <= AROUND_SIZE:
            return None
        try:
            detector = prepare_around(self.app.models["detection"], device, self._native_cache_dir,
                                      cpu_threads=self.cpu_threads, precision=precision)
            detector.session.on_failure = self._native_failed
            return detector
        except Exception as error:
            # Only a shortcut: every check then searches the whole picture, as before 7.6.7.
            log.warning("Search around a followed face is unavailable on %s (%s)", device, type(error).__name__)
            return None

    def _release_onnx_copies(self):
        # 6.12.0: OpenVINO runs and passed its warm-up. The ONNX Runtime copies
        # (316 MB on an N100 in GPU mode) are loaded again only if OpenVINO fails.
        self._native_originals = None
        gc.collect()

    def _restore_onnx_copies(self):
        if self._native_originals is None:
            import onnxruntime as ort
            providers, kwargs = self._onnx_reload
            self._native_originals = {
                task: ort.InferenceSession(str(model.model_file), providers=providers, **kwargs)
                for task, model in self.app.models.items()}
        for task, session in self._native_originals.items():
            self.app.models[task].session = session
            self.models[task]["providers"] = session.get_providers()

    @contextmanager
    def liveness_work(self, detector=None):
        """6.12.1: where a liveness call runs.

        Beside the shared model queue only while the face models run on a GPU and the
        liveness session itself runs on the CPU (checked from its providers); liveness calls
        then still run one at a time. Otherwise it shares the queue, as before. Decided per
        call, so a fallback to the CPU puts liveness back in the queue."""
        try:
            providers = detector.providers() if hasattr(detector, "providers") else None
        except Exception:
            providers = None
        parallel = str(self.native_device or "").startswith("GPU") and providers == ["CPUExecutionProvider"]
        # Every PAD call takes the same mutex, including calls straddling a backend
        # change. When needed, take the scheduler first to keep one lock order.
        with nullcontext() if parallel else self._lock("liveness"):
            with self._liveness_lock:
                self._liveness_started = time.perf_counter()
                try:
                    yield
                finally:
                    self._liveness_started = None

    def wakeup_work(self, *, shadow=False):
        """6.12.1: FaceID's own wake-up checks (after recognition) and shadow measurements (last)."""
        return self._lock.wakeup_work(shadow=shadow)

    def operation(self, name):
        """Name this thread's model calls in the scheduler statistics (e.g. 'anchor')."""
        return self._lock.operation(name)

    def _native_failed(self):
        # Called under the inference scheduler. Never retry the failed call.
        failed_device = self.native_device
        if failed_device is None:
            return
        scheduler = getattr(self, "_lock", None)
        if scheduler and not scheduler.drain_on_failure():
            return
        self._return_at = max(time.monotonic() + RETURN_AFTER, self._last_return + RETURN_AGAIN)
        requested_device = getattr(self, "_native_requested", None) or failed_device
        failed_precision = getattr(self, "native_precision", None)
        for model in self.app.models.values():
            model.session.on_failure = None
        if self._around_detector is not None:
            self._around_detector.session.on_failure = None
            self._around_detector = None
        self.backend_generation += 1
        self.native_device = None
        self.native_precision = None
        self.providers = ["CPUExecutionProvider"]
        log.error("OpenVINO device=%s precision=%s failed; invalidated recognition evidence",
                  failed_device, failed_precision)
        if failed_device:
            self.fallback_reason = f"openvino_{failed_device.split('.')[0].lower()}_runtime_failed"
        if failed_device and failed_device.startswith("GPU"):
            if failed_precision == "f16":
                # 6.12.0: the GPU in f32 (the 6.11.0 setting) before the CPU. 7.1.1: the same GPU.
                self._select_native((requested_device,), precision="f32")
            if self.native_device is None and self._native_cpu_devices:
                self._select_native(self._native_cpu_devices)
        if self.native_device is None:
            if hasattr(self, "_native_detector_static_shapes"):
                self.app.models["detection"].static_shape_sessions = self._native_detector_static_shapes
            try:
                self._restore_onnx_copies()
            except Exception:
                # Reload can fail transiently (for example during memory pressure).
                # Keep the original failing adapter retryable; never replay this call.
                self.native_device = failed_device
                self.native_precision = failed_precision
                self.providers = ["OpenVINONative"]
                if hasattr(self, "_native_detector_static_shapes"):
                    self.app.models["detection"].static_shape_sessions = False
                for model in self.app.models.values():
                    model.session.on_failure = self._native_failed
                self.fallback_reason = "onnx_runtime_reload_failed"
                self.backend_generation += 1
                raise
        else:
            self._release_onnx_copies()
        self.backend_generation += 1
        log.info("Recognition fallback device=%s precision=%s generation=%s",
                 self.native_device or "ONNX Runtime CPU", self.native_precision, self.backend_generation)

    def return_due(self):
        return self._home is not None and self._return_at is not None and time.monotonic() >= self._return_at

    def recovery_status(self):
        started = self._return_started
        seconds = max(0, time.monotonic() - started) if started is not None else 0
        pending = self._return_at is not None
        return {"degraded": pending, "preparing_seconds": int(seconds),
                "stalled": seconds >= DEVICE_CHANGE_LIMIT,
                "overlap_lost": not pending and self._home_overlap and not self._lock._overlap}

    def return_to_start_device(self, idle):
        """Prepare and probe detached sessions. Publish only a complete, current generation."""
        from .native_openvino import prepare_sessions, prepare_overlap

        device, precision, reason = self._home
        generation = self.backend_generation
        self._last_return = time.monotonic()
        self._return_at = self._last_return + RETURN_AGAIN
        self._return_started = self._last_return
        try:
            sessions, _, warm_ms = prepare_sessions(
                self.app.models, device, self.det_size, self._native_cache_dir,
                cpu_threads=self.cpu_threads, precision=precision)
            around = self._compile_around(device, precision)
            overlap = self._home_overlap and prepare_overlap(
                {task: SimpleNamespace(session=session) for task, session in sessions.items()}, around)
        except Exception as error:
            log.warning("OpenVINO %s is still unavailable (%s); trying again in a day", device, type(error).__name__)
            return False
        finally:
            self._return_started = None
        while True:
            while not idle():
                time.sleep(1)
            try:
                with self.background_work(timeout=1), self._lock("return"):
                    if self.backend_generation != generation:
                        return False            # another fault meanwhile
                    for model in self.app.models.values():
                        if hasattr(model.session, "on_failure"):
                            model.session.on_failure = None
                    self._use_native(device, sessions, warm_ms)
                    self._around_detector = around
                    self._lock._overlap = overlap
                    self.fallback_reason = reason
                    self._return_at = None
                    self.backend_generation += 1
                    self._native_originals = None
                break
            except TimeoutError:
                continue                        # a live call came first
        gc.collect()
        log.warning("Recognition returned to device=%s precision=%s after a fault", self.native_device, self.native_precision)
        return True

    def running_calls(self):
        """7.10.1: the model calls that run now, for the stall watch."""
        started = self._liveness_started
        return self._lock.running() + ([(("liveness", started), CALL_LIMIT)] if started is not None else [])

    def _prepare_embedding(self):
        """One CPU inference before event processing; never creates face evidence."""
        if self.providers != ["CPUExecutionProvider"]:
            self.embedding_warmup = {"state": "skipped_accelerated", "elapsed_ms": None}
            return
        model = self.app.models.get("recognition")
        size = getattr(model, "input_size", None)
        if (not callable(getattr(model, "get_feat", None)) or
                not isinstance(size, (list, tuple)) or len(size) != 2 or
                any(type(value) is not int or not 1 <= value <= 512 for value in size)):
            self.embedding_warmup = {"state": "unsupported", "elapsed_ms": None}
            return
        started = time.perf_counter()
        state = "ready"
        try:
            with self._lock("warmup"):
                # Same installed model/preprocessing. This local synthetic array
                # is not attached to any event, gallery, identity or liveness state.
                output = np.asarray(model.get_feat(np.zeros((size[1], size[0], 3), dtype=np.uint8)))
                if output.size == 0 or not np.all(np.isfinite(output)):
                    raise ValueError("invalid warmup output")
        except Exception:
            state = "failed"
            log.warning("embedding startup warmup failed; normal inference checks remain required")
        elapsed_ms = (time.perf_counter() - started) * 1000
        self.embedding_warmup = {"state": state, "elapsed_ms": round(elapsed_ms, 3)}
        log.info("embedding startup warmup state=%s elapsed_ms=%.1f", state, elapsed_ms)

    @staticmethod
    def providers_for_backend(backend: str, available: list[str]):
        backend = str(backend or "auto").lower()
        choices = {
            "cpu": ["CPUExecutionProvider"],
            "cuda": ["CUDAExecutionProvider", "CPUExecutionProvider"],
            "openvino": ["OpenVINOExecutionProvider", "CPUExecutionProvider"],
        }
        if backend == "auto":
            for name in ("CUDAExecutionProvider", "OpenVINOExecutionProvider"):
                if name in available:
                    return [name, "CPUExecutionProvider"]
            return ["CPUExecutionProvider"]
        requested = choices.get(backend)
        if requested is None:
            raise ValueError("backend must be auto, cpu, cuda or openvino")
        if requested[0] not in available:
            raise RuntimeError(
                f"requested backend {backend} is unavailable; providers: {available}"
            )
        return requested

    @property
    def active_backend(self):
        if self.native_device:
            return "openvino_gpu" if self.native_device.startswith("GPU") else "openvino_cpu"
        active = {model["providers"][0] for model in self.models.values() if model.get("providers")}
        if len(active) != 1:
            return "mixed" if active else "unknown"
        return active.pop().removesuffix("ExecutionProvider").lower()

    def health(self):
        with self._metrics_lock:
            samples = list(self._inference_ms)
            inference = {
                "calls": self._inference_calls,
                "failures": self._inference_failures,
                "samples": len(samples),
            }
        inference.update({
            "p50_ms": round(float(np.percentile(samples, 50)), 3) if samples else None,
            "p95_ms": round(float(np.percentile(samples, 95)), 3) if samples else None,
        })
        return {
            "backend": self.backend,
            "active_backend": self.active_backend,
            "hardware": {"cpu_budget": self.cpu_budget, "effective_cpu_threads": self.cpu_threads if self.cpu_tuning_applied else 0,
                         "openvino_devices": list(self.openvino_devices), "fallback_reason": self.fallback_reason,
                         "requested_backend": self.backend, "active_backend": self.active_backend},
            "native_device": self.native_device,
            "native_precision": self.native_precision,
            "backend_generation": self.backend_generation,
            "cpu_tuning": {"threads": self.cpu_threads, "allow_spinning": self.cpu_allow_spinning,
                           "applied": self.cpu_tuning_applied},
            "providers": self.providers,
            "available_providers": self.available_providers,
            "startup_seconds": round(self.startup_seconds, 3),
            "model_pack": getattr(self, "model_pack", "buffalo_l"),
            "det_size": self.det_size,
            "around_face": self._around_detector is not None,
            "runtime": dict(self.runtime),
            "models": {task: {**model, "providers": list(model["providers"])}
                       for task, model in self.models.items()},
            "inference": inference,
            "embedding": self._embedding_health(),
            "stream_detection": self._detection_health(),
            "scheduler": self._lock.report(),
        }

    def _detection_health(self):
        with self._metrics_lock:
            waits = list(self._detection_wait_ms)
            computes = list(self._detection_compute_ms)
            result = {"calls": self._detection_calls, "failures": self._detection_failures,
                      "frame_requests": self._stream_frame_requests,
                      "unavailable_frames": self._stream_frame_unavailable,
                      "rejected_frames": self._stream_frame_rejected,
                      "reused_results": self._stream_detection_reused,
                      "samples": len(computes)}
        for name, samples in (("scheduler_wait", waits), ("compute", computes)):
            result[name] = {
                "p50_ms": round(float(np.percentile(samples, 50)), 3) if samples else None,
                "p95_ms": round(float(np.percentile(samples, 95)), 3) if samples else None,
            }
        return result

    def _embedding_health(self):
        with self._metrics_lock:
            waits = list(self._embedding_wait_ms)
            computes = list(self._embedding_compute_ms)
            result = {"calls": self._embedding_calls, "failures": self._embedding_failures,
                      "samples": len(computes), "warmup": dict(self.embedding_warmup)}
        for name, samples in (("scheduler_wait", waits), ("compute", computes)):
            result[name] = {
                "p50_ms": round(float(np.percentile(samples, 50)), 3) if samples else None,
                "p95_ms": round(float(np.percentile(samples, 95)), 3) if samples else None,
            }
        return result

    def live_work(self):
        return self._lock.live_work()

    def live_io(self):
        return self._lock.live_io()

    def live_activity(self):
        return self._lock.live_activity()

    def local_gpu_work(self, *, continuity_in=None, pending=False, motion=False, entry=False):
        return self._lock.local_gpu_work(continuity_in=continuity_in, pending=pending, motion=motion, entry=entry)

    def prefer_local_embedding(self):
        self._lock.prefer_local_embedding()

    def model_work(self):
        # Liveness shares the same scheduler as detection/embedding.
        return self._lock

    def detect_frame_record(self, reader, *, admit=None, preferred=None, around=(), whole=True, select_region=None):
        """Admit latest distinct input after scheduling, before costly detection.

        Local arrival age applies when processing starts, not after inference.
        The caller still validates generation, event and evidence expiry before
        accepting/submitting results. Rejection never masquerades as no face.

        ``around`` (7.6.7): the boxes of faces that are already followed. One that the whole
        picture does not show is also searched in a square around its last place. With
        ``whole`` false the square of the one followed face comes first and is enough when it
        shows that face; the record's ``whole_picture`` says what was searched.
        An optional select_region callback chooses (around, whole) on the
        admitted frame after queueing. A cached full scan remains authoritative.
        """
        queued = time.perf_counter()
        with self._lock("detect"):
            scheduled = time.perf_counter()
            if (preferred is not None and self._lock._kind() == CONFIRMATION
                    and getattr(self._lock._local, 'pending', False)
                    and 0 <= time.monotonic() - preferred['arrived'] <= .50
                    and reader.record_is_current(preferred)):
                record = dict(preferred, buffered_followup=True)
            else:
                record = reader.frame_record()
            with self._metrics_lock:
                self._stream_frame_requests += 1
            started = time.monotonic()
            if record is None or not 0 <= started-record['arrived'] <= 1:
                with self._metrics_lock:
                    self._stream_frame_unavailable += 1
                return None, []
            record['processing_started_monotonic'] = started
            record['processing_age_ms'] = (started-record['arrived'])*1000
            record['detection_scheduler_wait_ms'] = (scheduled-queued)*1000
            record['detection_blocked_by'] = self._lock.top_blocker()
            if admit is not None and not admit(record):
                record['processing_rejected'] = 'duplicate_frame'
                with self._metrics_lock:
                    self._stream_frame_rejected += 1
                return record, []
            # An observer and the native trigger can ask for the same latest
            # image. Admission still runs for each caller, and embedding must
            # only mutate that caller's copy of the detected faces.
            backend = (self, self.backend_generation)
            get_cached = getattr(type(reader), 'frame_detections', None)
            remember = getattr(type(reader), 'remember_frame_detections', None)
            if get_cached is not None:
                cached = get_cached(reader, record, backend)
                if cached is not None:
                    found = _copy_detections(cached)
                    record['detection_compute_ms'] = 0.0
                    with self._metrics_lock:
                        self._stream_detection_reused += 1
                    return record, found
            compute_started = time.perf_counter()
            failed = False
            try:
                if select_region is not None:
                    around, whole = select_region(record)
                found, record['whole_picture'] = self._search(record['image'], around, whole)
            except Exception:
                failed = True
                raise
            finally:
                compute_ms = (time.perf_counter()-compute_started)*1000
                record['detection_compute_ms'] = compute_ms
                with self._metrics_lock:
                    self._detection_calls += 1
                    self._detection_failures += int(failed)
                    self._detection_wait_ms.append((scheduled-queued)*1000)
                    self._detection_compute_ms.append(compute_ms)
            if remember is not None and record['whole_picture']:
                remember(reader, record, backend, _copy_detections(found))
            if found:
                self._lock.expect_embedding()
            return record, found

    def detect_faces(self, bgr: np.ndarray):
        return self.faces(bgr, recognize=False)

    def _detect_faces(self, bgr: np.ndarray, detector=None):
        # Same detector invocation and Face construction as installed
        # FaceAnalysis.get; only recognition is deferred for live access.
        from insightface.app.common import Face
        detector = detector or self.app.det_model
        if str(getattr(self, 'native_device', '')).startswith('GPU'):
            from .native_openvino import live_detector
            detector = live_detector(detector)
        bboxes, kpss = detector.detect(bgr, max_num=0, metric="default")
        return [Face(bbox=bboxes[i, 0:4], det_score=bboxes[i, 4],
                     kps=None if kpss is None else kpss[i])
                for i in range(bboxes.shape[0])]

    def _search(self, bgr, around, whole):
        """The faces, and whether the whole picture was searched.

        The detector shrinks a whole picture to 640 pixels and misses small faces that the square
        shows, so a followed face is looked for in both before it counts as gone."""
        near = {}
        if around and not whole:
            near[0], cut = self._detect_around(bgr, around[0])
            if not cut and len(near[0]) == 1 and self._at(near[0][0], around[0], .5):
                return near[0], False
        found = self._detect_faces(bgr)
        for number, box in enumerate(around):
            # A small neighbour visible only in the square must still count
            # when the full-frame search finds the followed face.
            if number in near or not any(self._at(face, box, .5) for face in found):
                faces = near[number] if number in near else self._detect_around(bgr, box)[0]
                found = found + [face for face in faces if not any(self._at(face, other.bbox) for other in found)]
        return found, True

    @staticmethod
    def _at(face, box, margin=0.):
        """Is the face's centre in the box, widened by ``margin`` of its size on each side?"""
        x1, y1, x2, y2 = box
        dx, dy = (x2 - x1) * margin, (y2 - y1) * margin
        return (x1 - dx <= (face.bbox[0] + face.bbox[2]) / 2 <= x2 + dx
                and y1 - dy <= (face.bbox[1] + face.bbox[3]) / 2 <= y2 + dy)

    def _detect_around(self, bgr: np.ndarray, box):
        """7.6.7: the faces completely inside a square around a followed face, at the camera's own
        resolution, and whether the square cuts another one."""
        if self._around_detector is None:
            return [], False
        from .native_openvino import AROUND_SIZE
        height, width = bgr.shape[:2]
        x1, y1, x2, y2 = (float(value) for value in box)
        side = int(max(AROUND_SIZE, self.AROUND_FACES * max(x2 - x1, y2 - y1)))
        left = int(min(max(0, (x1 + x2 - side) / 2), max(0, width - side)))
        top = int(min(max(0, (y1 + y2 - side) / 2), max(0, height - side)))
        part = bgr[top:top + side, left:left + side]
        part_height, part_width = part.shape[:2]
        offset = np.array([left, top], np.float32)
        faces, cut = [], False
        for face in self._detect_faces(part, self._around_detector):
            x1, y1, x2, y2 = face.bbox
            if (x1 < 1 and left or y1 < 1 and top or x2 > part_width - 1 and left + part_width < width
                    or y2 > part_height - 1 and top + part_height < height):
                cut = True
                continue
            face.bbox = face.bbox + np.tile(offset, 2)
            if face.kps is not None:
                face.kps = face.kps + offset
            faces.append(face)
        return faces, cut

    def embed_face(self, bgr: np.ndarray, face, *, timings=None):
        if timings is not None:
            timings.clear()
        if getattr(face, "embedding", None) is not None:
            return face
        queued = time.perf_counter()
        with self._lock("embed"):
            self._embed_locked(bgr, face, queued, timings)
        return face

    def embed_local_pair(self, bgr, faces):
        """Two independently aligned faces from one local frame, one queue admission."""
        if len(faces) != 2:
            raise ValueError('expected exactly two faces')
        timings = [{}, {}]
        queued = time.perf_counter()
        with self._lock('embed'):
            self._embed_locked(bgr, faces[0], queued, timings[0])
            self._embed_locked(bgr, faces[1], None, timings[1])
        return timings

    def _embed_locked(self, bgr, face, queued, timings):
        started = time.perf_counter()
        wait = started - queued if queued is not None else 0.0
        if timings is not None:
            timings["embedding_scheduler_wait"] = wait
        # A concurrent caller may have populated this exact face object
        # while we waited. Do not calculate the same embedding twice.
        if getattr(face, "embedding", None) is not None:
            return face
        failed = False
        try:
            self.app.models["recognition"].get(bgr, face)
        except Exception:
            failed = True
            raise
        finally:
            compute = time.perf_counter() - started
            if timings is not None:
                timings["embedding_compute"] = compute
            with self._metrics_lock:
                self._embedding_calls += 1
                self._embedding_failures += int(failed)
                self._embedding_wait_ms.append(wait * 1000)
                self._embedding_compute_ms.append(compute * 1000)
        return face

    def faces(self, bgr: np.ndarray, *, recognize: bool = True):
        with self._lock("faces"):
            # Measure inference only; waiting for another caller is excluded.
            started = time.perf_counter()
            failed = False
            try:
                return self.app.get(bgr) if recognize else self._detect_faces(bgr)
            except Exception:
                failed = True
                raise
            finally:
                elapsed_ms = (time.perf_counter() - started) * 1000
                with self._metrics_lock:
                    self._inference_calls += 1
                    self._inference_failures += int(failed)
                    self._inference_ms.append(elapsed_ms)

    def background_work(self, *, timeout=None):
        return self._lock.background_work(timeout=timeout)

    @staticmethod
    def best_face(faces, min_px: int = 48, min_det: float = 0.55):
        """Größtes Gesicht, das Mindestgröße und Detection-Score erfüllt."""
        best, best_area = None, 0
        for f in faces:
            w = f.bbox[2] - f.bbox[0]
            h = f.bbox[3] - f.bbox[1]
            if w < min_px or h < min_px or f.det_score < min_det:
                continue
            if w * h > best_area:
                best, best_area = f, w * h
        return best


def find_face_padded(engine: "FaceEngine", bgr: np.ndarray, min_px: int = 60):
    """Detection mit Fallback für formatfüllende Porträts (SCRFD übersieht extreme
    Close-ups) — bei Bedarf mit Rand gepolstert erneut suchen.
    -> (face, bild) — bild ist ggf. die gepolsterte Variante, zu der die bbox passt."""
    face = FaceEngine.best_face(engine.faces(bgr), min_px=min_px)
    if face is not None:
        return face, bgr
    pad = int(0.3 * max(bgr.shape[:2]))
    padded = cv2.copyMakeBorder(bgr, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=(40, 40, 40))
    face = FaceEngine.best_face(engine.faces(padded), min_px=min_px)
    return face, padded


def crop_face(bgr: np.ndarray, bbox, margin: float = 0.35) -> np.ndarray:
    x1, y1, x2, y2 = [int(v) for v in bbox]
    mx, my = int((x2 - x1) * margin), int((y2 - y1) * margin)
    h, w = bgr.shape[:2]
    return bgr[max(0, y1 - my) : min(h, y2 + my), max(0, x1 - mx) : min(w, x2 + mx)]
