"""Turn noisy detector observations into useful human-facing visits."""
from __future__ import annotations

import threading
import time

# Native sighting lifetime and the reporting gap for short track splits.
HOLD_SECONDS = 2.0     # valid frames without a face before the sighting ends
STALE_SECONDS = 1.0    # no fresh frame for this long: stream unavailable
LOCAL_VISIT_GAP = HOLD_SECONDS + STALE_SECONDS


class RecognitionSessionTracker:
    """Classify a recognition as an arrival, camera move, or quiet update.

    Every observation refreshes the session. A continuously visible person therefore
    produces one arrival, while a real absence followed by a return starts a new visit.
    """

    def __init__(self, gap_seconds: float = 300):
        self.gap_seconds = max(30.0, float(gap_seconds))
        self._sessions: dict[str, dict] = {}
        self._lock = threading.Lock()

    def classify(self, person: str, camera: str, ts: float | None = None) -> str:
        return self.classify_visit(person, camera, ts)[0]

    def classify_visit(self, person: str, camera: str, ts: float | None = None,
                       event_id: str | None = None, *, new_visit: bool = False):
        """6.12.2: also name the visit, i.e. its first event on this camera.

        A repeat (same person, same camera, within the window) belongs to the visit of the
        recognition that opened it; an arrival or a camera move opens a new visit. A
        continuous or presence-mode sighting (``new_visit``) is always its own visit.
        """
        observed_ts = float(ts or time.time())
        key = str(person).strip().casefold()
        with self._lock:
            previous = self._sessions.get(key)
            if previous is None or observed_ts - previous["ts"] > self.gap_seconds:
                occurrence = "arrival"
            elif previous["camera"] != camera:
                occurrence = "camera_transition"
            else:
                occurrence = "presence_update"
            if new_visit and occurrence == "presence_update":
                occurrence = "arrival"
            visit = (previous.get("visit") if occurrence == "presence_update" else None) or event_id
            self._sessions[key] = {"camera": camera, "ts": observed_ts, "visit": visit}
            cutoff = observed_ts - self.gap_seconds * 4
            self._sessions = {
                session_key: session
                for session_key, session in self._sessions.items()
                if session["ts"] >= cutoff
            }
            return occurrence, visit
