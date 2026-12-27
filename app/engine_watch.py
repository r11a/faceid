"""7.10.1: a model call that never returns silences every camera; a faulty GPU leaves FaceID slow.

One small thread looks once a second. It takes no part in recognition."""
from __future__ import annotations

import faulthandler
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

from . import edition
from .engine import DEVICE_CHANGE_LIMIT

log = logging.getLogger("faceid.engine")
RESTART_FILE = "self-restart.json"


def restart():
    """Start again at once: nothing can end a stuck call inside this process."""
    if edition.standalone():
        os._exit(1)             # Docker (restart: unless-stopped) starts it again
    # Home Assistant restarts a stopped add-on only with its Watchdog on, so replace the process.
    # Nothing of the stuck process (camera streams, GPU) may stay open in the new one.
    for number in os.listdir("/proc/self/fd"):
        if int(number) > 2:
            try:
                os.set_inheritable(int(number), False)
            except OSError:
                pass
    os.execv(sys.executable, [sys.executable, "-m", "app.main"])


def last_restart(data_dir: Path, within=86400):
    """When FaceID last restarted itself, if that was in the last day."""
    try:
        at = float(json.loads((data_dir / RESTART_FILE).read_text("utf-8"))["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return at if 0 <= time.time() - at < within else None


class EngineWatch:
    def __init__(self, engine, data_dir: Path, idle, restart=restart):
        self.engine, self.data_dir, self.idle, self.restart = engine, data_dir, idle, restart
        self.seen = {}
        self.returning = None

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="faceid-engine-watch").start()

    def run(self):
        while True:
            time.sleep(1)
            try:
                self.check()
            except Exception:
                log.exception("engine watch failed")

    def check(self):
        # Counts its own looks, so a paused computer or a changed clock is not a stuck call.
        calls = self.engine.running_calls()
        self.seen = {call: self.seen.get(call, 0) + 1 for call, _ in calls}
        for call, limit in calls:
            if self.seen[call] >= limit:
                return self.stuck(call[0], limit)
        if self.returning is not None and self.returning.is_alive():
            # Only a wedged native compiler warrants a process replacement. An idle
            # wait has no deadline. Keep live inference on fallback while busy.
            if getattr(type(self.engine), "restart_stalled_recovery", True) and hasattr(type(self.engine), "recovery_status"):
                state = self.engine.recovery_status()
                if (state["preparing_seconds"] >= 2 * DEVICE_CHANGE_LIMIT
                        and not calls and not last_restart(self.data_dir) and self.idle()
                        and self.engine.recovery_status()["preparing_seconds"] >= 2 * DEVICE_CHANGE_LIMIT):
                    return self.stuck("device recovery", 2 * DEVICE_CHANGE_LIMIT)
            return
        if self.engine.return_due() and self.idle():
            self.returning = threading.Thread(target=self.engine.return_to_start_device, args=(self.idle,),
                                              daemon=True, name="faceid-engine-return")
            self.returning.start()

    def stuck(self, name, limit):
        log.critical("The model call %s has not returned for %d seconds; FaceID restarts itself", name, limit)
        try:
            faulthandler.dump_traceback(all_threads=True)       # where it is stuck, for the log
            (self.data_dir / RESTART_FILE).write_text(json.dumps({"at": time.time(), "call": name}), "utf-8")
        except Exception:
            log.exception("the reason for the restart could not be saved")
        self.restart()
