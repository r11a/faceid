"""7.6.11: the one ordered writer for history rows and pictures. Recognition never waits for it.

Jobs run in the order they were submitted, so a recognition's final rows always follow the
sample rows queued before them; nobody has to wait for the queue to drain first. Under load:

- a job with a ``key`` that is still waiting is replaced by the newer one (merged),
- an intermediate job without a key is dropped once ``limit`` intermediate jobs wait,
- a ``final`` job is never merged away; 7.6.12: beyond ``final_limit`` waiting final jobs a new
  one is refused and counted as ``lost``, with an error in the log,
- 7.6.12: pictures (arrays among the arguments) wait up to ``byte_limit`` bytes in all; a picture
  job beyond that is dropped (counted). 7.6.13: final jobs too, and the one being written counts;
  a picture is always an argument, never inside the function, and never in one job with the rows.

A locked or busy database is retried in place, backing off to 4 s, for up to a minute; then the
job counts as failed. Every merge, drop, loss, retry and failure is counted for the health page and
captures, with the slowest write of the last minute.
"""
import collections
import logging
import sqlite3
import threading
import time

log = logging.getLogger("faceid.history")

LIMIT = 200            # intermediate jobs that may wait before new ones are dropped
FINAL_LIMIT = 2000     # 7.6.12: final jobs that may wait; about an hour of visits at a busy door
BYTE_LIMIT = 64 << 20  # 7.6.12: pictures that may wait, in bytes
RETRY_BUDGET = 60.0    # a locked database: the oldest write keeps trying this long, in order
REPORT_SECONDS = 60    # at most one warning a minute about lost history


def _locked(exc):
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _size(args, kwargs):
    """Bytes of the pictures (arrays of two or more dimensions) a job keeps in memory. A cut-out
    keeps the whole picture it was cut from."""
    total = 0
    for value in (*args, *kwargs.values()):
        if getattr(value, "ndim", 0) >= 2:
            while getattr(getattr(value, "base", None), "nbytes", None) is not None and hasattr(value.base, "ndim"):
                value = value.base
            total += int(value.nbytes)
    return total


class HistoryWriter:
    def __init__(self, *, limit=LIMIT, final_limit=FINAL_LIMIT, byte_limit=BYTE_LIMIT,
                 retry_budget=RETRY_BUDGET, clock=time.monotonic, start=True):
        self.limit, self.retry_budget, self.clock = int(limit), float(retry_budget), clock
        self.final_limit, self.byte_limit = int(final_limit), int(byte_limit)
        self._cond = threading.Condition()
        self._jobs = collections.deque()
        self._keyed = {}
        self._intermediate = 0
        self._finals = 0
        self._bytes = 0
        self._running = None
        self._stopping = threading.Event()
        self._reported = None
        self._slowest = (0.0, None)     # (ms, when): the slowest write of the last minute
        self.counts = dict(written=0, merged=0, dropped=0, lost=0, retried=0, failed=0)
        self._thread = None
        if start:
            self._thread = threading.Thread(target=self._run, daemon=True, name="faceid-history")
            self._thread.start()

    def submit(self, fn, *args, key=None, final=False, **kwargs):
        """Queue one write. Never blocks the caller. 'closed' after shutdown: run it yourself."""
        size = _size(args, kwargs)
        with self._cond:
            if self._stopping.is_set():
                return "closed"
            if key is not None and key in self._keyed:
                job = self._keyed[key]
                if size and self._bytes - job["bytes"] + size > self.byte_limit:
                    self.counts["dropped"] += 1
                    self._report_loss()
                    return "dropped"
                self._bytes += size - job["bytes"]
                if final and not job["final"]:
                    self._intermediate -= 1
                    self._finals += 1
                job["fn"], job["args"], job["kwargs"], job["bytes"] = fn, args, kwargs, size
                job["final"] = job["final"] or final
                self.counts["merged"] += 1
                return "merged"
            if final and self._finals >= self.final_limit:
                self.counts["lost"] += 1
                self._report_loss(final=True)
                return "lost"
            if (not final and self._intermediate >= self.limit) or (size and self._bytes + size > self.byte_limit):
                self.counts["dropped"] += 1
                self._report_loss()
                return "dropped"
            job = dict(fn=fn, args=args, kwargs=kwargs, key=key, final=final, queued=self.clock(), bytes=size)
            self._jobs.append(job)
            self._bytes += size
            if key is not None:
                self._keyed[key] = job
            if final:
                self._finals += 1
            else:
                self._intermediate += 1
            self._cond.notify_all()
            return "queued"

    def _take(self):
        with self._cond:
            while not self._jobs:
                if self._stopping.is_set():
                    return None
                self._cond.wait(1.0)
            job = self._jobs.popleft()
            if job["key"] is not None and self._keyed.get(job["key"]) is job:
                del self._keyed[job["key"]]
            if job.get("barrier"):
                pass
            elif job["final"]:
                self._finals -= 1
            else:
                self._intermediate -= 1
            self._running = job
            return job

    def _run(self):
        while True:
            job = self._take()
            if job is None:
                return
            try:
                self._execute(job)
            finally:
                with self._cond:
                    self._running = None
                    self._bytes -= job.get("bytes", 0)
                    self._cond.notify_all()
                job = None      # an idle writer keeps no picture

    def _execute(self, job):
        if job.get("barrier"):
            job["fn"]()
            return
        started, delay = self.clock(), .25
        while True:
            try:
                began = self.clock()
                job["fn"](*job["args"], **job["kwargs"])
                took = (self.clock() - began) * 1000
                with self._cond:
                    self.counts["written"] += 1
                    ms, when = self._slowest
                    if when is None or took >= ms or self.clock() - when > REPORT_SECONDS:
                        self._slowest = (took, self.clock())
                return
            except sqlite3.OperationalError as exc:
                left = self.retry_budget - (self.clock() - started)
                if _locked(exc) and left > 0 and not self._stopping.is_set():
                    with self._cond:
                        self.counts["retried"] += 1
                    self._stopping.wait(min(delay, left))
                    delay = min(delay * 2, 4.0)
                    continue
                with self._cond:
                    self.counts["failed"] += 1
                    self._report_loss()
                return
            except Exception:
                with self._cond:
                    self.counts["failed"] += 1
                log.exception("History write failed")
                return

    def _report_loss(self, final=False):
        # The caller holds the condition.
        now = self.clock()
        if self._reported is None or now - self._reported >= REPORT_SECONDS:
            self._reported = now
            (log.error if final or self.counts["lost"] else log.warning)(
                "History busy: %d writes dropped, %d recognitions not recorded, %d failed so far; "
                "recognition and Access1 are not affected",
                self.counts["dropped"], self.counts["lost"], self.counts["failed"])

    def flush(self, timeout=None):
        """Wait until every job submitted so far has run. False when the timeout passed first."""
        with self._cond:
            if (not self._jobs and self._running is None) or self._stopping.is_set():
                return True
            # A barrier job marks the current end of the queue; jobs run in order.
            seen = []
            self._jobs.append(dict(fn=lambda: seen.append(True), args=(), kwargs={}, key=None,
                                   final=True, queued=self.clock(), barrier=True))
            self._cond.notify_all()
            return self._cond.wait_for(lambda: bool(seen), timeout)

    def status(self):
        with self._cond:
            oldest = self._jobs[0]["queued"] if self._jobs else (
                self._running["queued"] if self._running else None)
            ms, when = self._slowest
            return dict(self.counts, waiting=len(self._jobs) + (self._running is not None),
                        oldest_seconds=round(self.clock() - oldest, 3) if oldest is not None else 0.0,
                        limit=self.limit, final_limit=self.final_limit,
                        waiting_mb=round(self._bytes / 1048576, 1),
                        slowest_write_ms=round(ms, 1) if when is not None and self.clock() - when <= REPORT_SECONDS else 0.0)

    def shutdown(self, wait=True, timeout=None):
        """Run what is queued (when `wait`), then stop. Later submissions return 'closed'."""
        if wait:
            self.flush(timeout)
        self._stopping.set()
        with self._cond:
            self._cond.notify_all()
        if wait and self._thread is not None:
            self._thread.join(timeout)
