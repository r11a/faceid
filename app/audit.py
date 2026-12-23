"""Persistent, append-only recognition audit backed by SQLite."""
import hashlib
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from .realtime import RevisionFeed
from .presence import LOCAL_VISIT_GAP

log = logging.getLogger(__name__)


def _visit_member(alias: str) -> str:
    """6.12.2: a recognition that still counts in its visit (not corrected to someone else)."""
    return (f"{alias}.visit_event_id IS NOT NULL AND {alias}.status='recognized' "
            f"AND ({alias}.ground_truth IS NULL OR {alias}.ground_truth={alias}.person)")


_SAME_VISIT = ("n.visit_event_id=events.visit_event_id AND n.camera=events.camera "
               f"AND n.person=events.person AND {_visit_member('n')}")


def _visit_visible(date_to: bool = False, *, passages: bool = False) -> str:
    """6.12.2: lists show each visit once, as its latest recognition (within the dates).

    Rows without a visit keep the 6.12.1 rule (repeats hidden); a recognition corrected
    to someone else leaves its visit and shows on its own.
    """
    newer = ("COALESCE(n.start_ts,n.updated_ts)>COALESCE(events.start_ts,events.updated_ts) OR "
             "(COALESCE(n.start_ts,n.updated_ts)=COALESCE(events.start_ts,events.updated_ts) "
             "AND n.event_id>events.event_id)")
    cutoff = " AND COALESCE(n.start_ts,n.updated_ts)<=?" if date_to else ""
    bound, overlap = cutoff, ""
    if passages:
        # A long track may contain several shorter ones. Look at the
        # furthest end reached so far within this person's camera visit.
        # The short split allowance applies to starts only, never to exits.
        bound += (" AND COALESCE(n.start_ts,n.updated_ts)<=MAX("
                  f"COALESCE(events.start_ts,events.updated_ts)+{LOCAL_VISIT_GAP},"
                  "COALESCE((SELECT MAX(p.end_ts) FROM events p"
                  " WHERE p.visit_event_id=events.visit_event_id"
                  " AND p.camera=events.camera AND p.person=events.person"
                  f" AND {_visit_member('p')}"
                  " AND COALESCE(p.start_ts,p.updated_ts)<=COALESCE(events.start_ts,events.updated_ts)),0))")
        # A native track can resume under a new visit ID while the old track
        # is closing. Collapse only actual overlap in personal history. No
        # grace period across visits, no changes to evidence or access. Keep
        # expression bounds on both sides for an events_wall_time range scan.
        overlap = (
            " AND NOT (events.event_id GLOB 'native-*' AND events.start_ts IS NOT NULL"
            " AND events.end_ts IS NOT NULL AND events.camera!=''"
            " AND events.ground_truth IS NULL AND EXISTS (SELECT 1 FROM events n"
            " WHERE COALESCE(n.start_ts,n.updated_ts)>=COALESCE(events.start_ts,events.updated_ts)"
            " AND COALESCE(n.start_ts,n.updated_ts)<COALESCE(events.end_ts,0)"
            " AND n.start_ts IS NOT NULL"
            f" AND ({newer}){cutoff} AND n.camera=events.camera AND n.person=events.person"
            " AND n.event_id GLOB 'native-*' AND n.ground_truth IS NULL"
            f" AND n.visit_event_id!=events.visit_event_id AND {_visit_member('n')}))")
    return (f"(CASE WHEN {_visit_member('events')} THEN NOT EXISTS (SELECT 1 FROM events n "
            f"WHERE {_SAME_VISIT} "
            f"AND ({newer}){bound}){overlap} "
            "ELSE (COALESCE(events.occurrence,'')!='presence_update' "
            "OR events.visit_event_id IS NOT NULL) END)")


_VISIT_COUNT = (
    f"CASE WHEN {_visit_member('events')} THEN (SELECT COUNT(*) FROM events n "
    f"WHERE {_SAME_VISIT}) ELSE 1 END AS visit_count"
)
_VISIT_COLUMNS = (
    f"{_VISIT_COUNT}, "
    f"CASE WHEN {_visit_member('events')} THEN (SELECT MIN(COALESCE(n.start_ts,n.updated_ts)) "
    f"FROM events n WHERE {_SAME_VISIT}) "
    "ELSE COALESCE(events.start_ts,events.updated_ts) END AS visit_first_ts"
)


class AuditStore:
    def __init__(self, path: Path, retention_days: int = 90):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.evidence_dir = self.path.parent / "audit_images"
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.keep_open = False      # 7.6.7: main.py turns it on, see _stay_open
        self._held = None
        self._held_used = 0.0
        self._held_lock = threading.Lock()
        self.revisions = RevisionFeed()
        self.evidence_known_days = 30
        self.evidence_unknown_days = 14
        self.evidence_known_max = 300
        self.evidence_unknown_max = 300
        self._evidence_since_prune = 0
        self.retention_days = retention_days
        # 7.6.11: Access1 requests live in their own journal (access1_journal); retention and a
        # person's deletion reach it through here. ``defer`` hands small follow-up writes to the
        # history writer, so a caller that holds an event's lock never waits for the database.
        self.request_journal = None
        self.defer = None
        self._wal_ready = False
        self._evidence_lock = threading.Lock()
        self._retention_lock = threading.RLock()
        self._final_evidence = OrderedDict()
        # 7.6.12: events of a deleted person. Writes still queued for them are skipped, so a late
        # writer cannot bring the history back; their remaining clean-up resumes after a failure.
        self._erased = OrderedDict()
        for unfinished in self.evidence_dir.glob("*.tmp"):      # a crash while a picture was written
            unfinished.unlink(missing_ok=True)
        self._init_db()
        self.prune(retention_days)

    def evidence_path(self, event_id: str) -> Path:
        safe_name = hashlib.sha256(event_id.encode("utf-8")).hexdigest()
        return self.evidence_dir / f"{safe_name}.jpg"

    def save_evidence(self, event_id: str, image, *, provisional: bool = False) -> Path | None:
        """Persist a compact review image so verification survives Frigate retention.

        7.6.11: a provisional picture (the wake-up frame, a rejected face) waits in the history
        writer and may run late; it never replaces the event's final picture once that is saved."""
        target = self.evidence_path(event_id)
        try:
            def current():
                if event_id in self._erased or (provisional and event_id in self._final_evidence):
                    return False
                if not provisional:
                    self._final_evidence[event_id] = None
                    while len(self._final_evidence) > 4096:
                        self._final_evidence.popitem(last=False)
                return True
            if not self._save_picture(target, image, current):
                return None
            if event_id.startswith("faceid-"):
                self._later(self._touch, event_id, key=("touch", event_id))
            self._evidence_since_prune += 1
            if self._evidence_since_prune >= 25:
                self._evidence_since_prune = 0
                self._later(self._prune_current, key=("prune_evidence",))
            return target
        except (OSError, ValueError):
            return None

    def _save_picture(self, target: Path, image, current) -> bool:
        """7.6.13: written beside its place first, without a lock. Then, one at a time with a
        deletion, it is put in place only when `current()` still holds."""
        written = self._write_picture(target, image)
        if not written:
            return False
        try:
            with self._evidence_lock:
                if not current():
                    return False
                written.replace(target)
                return True
        finally:
            written.unlink(missing_ok=True)

    @staticmethod
    def _write_picture(target: Path, image) -> Path | None:
        if image is None:
            return None
        import cv2

        temporary = target.with_name(f"{target.stem}.{uuid4().hex}.tmp")
        try:
            ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 88])
            if not ok:
                return None
            temporary.write_bytes(encoded.tobytes())
            return temporary
        except (OSError, ValueError):
            temporary.unlink(missing_ok=True)
            return None

    def better_picture_path(self, event_id: str) -> Path:
        return self.evidence_path(event_id).with_suffix(".better.jpg")

    def save_better_picture(self, event_id: str, image, taken_ts: float):
        """7.6.10: a clearer, later picture of a recognized person, for display. It stays beside the
        picture of the recognition and goes with it; the new `updated_ts` makes the pages load it."""
        def current():
            return event_id not in self._erased and self.evidence_path(event_id).is_file()
        if not current() or not self._save_picture(self.better_picture_path(event_id), image, current):
            return
        with self._lock, self._connection() as con:
            kept = con.execute("UPDATE events SET better_picture_ts=?, updated_ts=? WHERE event_id=?",
                               (taken_ts, time.time(), event_id)).rowcount
        if not kept or not self.evidence_path(event_id).is_file():      # deleted meanwhile
            self.better_picture_path(event_id).unlink(missing_ok=True)

    def _remove_pictures(self, event_id: str):
        with self._evidence_lock:
            self.better_picture_path(event_id).unlink(missing_ok=True)
            self.evidence_path(event_id).unlink(missing_ok=True)

    def save_search_image(self, event_id: str, path: Path, data: bytes):
        """7.6.13: a face-search picture, one at a time with the deletion of its event."""
        from .gallery import _atomic_write_bytes
        with self._evidence_lock:
            if event_id not in self._erased:
                _atomic_write_bytes(path, data)

    def _later(self, fn, *args, key=None, **kwargs):
        defer = getattr(self, "defer", None)
        if defer is None:
            fn(*args, **kwargs)
        else:
            defer(fn, *args, key=key, **kwargs)

    def _touch(self, event_id: str):
        if event_id in self._erased:
            return
        with self._lock, self._connection() as con:
            con.execute("UPDATE events SET updated_ts=? WHERE event_id=?", (time.time(), event_id))

    def _connect(self):
        con = sqlite3.connect(self.path, timeout=10)
        if not getattr(self, "_wal_ready", False):
            # 7.6.11: WAL is a property of the file; set it once, not on every connection.
            con.execute("PRAGMA journal_mode=WAL")
            self._wal_ready = True
        # 7.2.1: WAL + NORMAL. Commits no longer wait for the disk; a slow disk sync on the
        # N100 held the write lock for seconds and stalled the Access1 request (capture 58).
        # Still atomic and crash-safe; only a power cut can drop the newest history rows.
        con.execute("PRAGMA synchronous=NORMAL")
        return con

    def _stay_open(self):
        """7.6.7: keep one extra connection open while the history is being written.

        When its last connection closes, SQLite moves the new rows into the main file and waits
        for the disk. That happened after every single write (40 ms on the N100), also between a
        recognition and its door request. Reads do not count: the job queue reads every 2 seconds."""
        with self._held_lock:
            self._held_used = time.monotonic()
            if self._held is None:
                try:
                    con = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
                    con.execute("SELECT COUNT(*) FROM sqlite_master").fetchall()   # a first read attaches it
                    self._held = con
                except sqlite3.Error:
                    pass    # only a shortcut; the caller's own connection reports a real fault

    def settle(self, quiet_seconds: float = 5.0):
        """Close the extra connection a few seconds after the last write: everything is then in the
        main file and on the disk, as a file backup, a restart or a power cut needs it."""
        with self._held_lock:
            if self._held is None or time.monotonic() - self._held_used < quiet_seconds:
                return
            con, self._held = self._held, None
        try:
            con.close()
        except sqlite3.Error:
            log.warning("history database: closing the idle connection failed", exc_info=True)

    @contextmanager
    def _connection(self):
        con = self._connect()
        try:
            with con:
                yield con
            if con.total_changes:
                if self.keep_open:
                    self._stay_open()
                self.revisions.publish()
        finally:
            con.close()

    def _init_db(self):
        with self._lock, self._connection() as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY,
                    camera TEXT NOT NULL,
                    start_ts REAL,
                    end_ts REAL,
                    status TEXT NOT NULL DEFAULT 'processing',
                    person TEXT,
                    score REAL,
                    margin REAL,
                    confirmations INTEGER NOT NULL DEFAULT 0,
                    created_ts REAL NOT NULL,
                    updated_ts REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    ts REAL NOT NULL,
                    status TEXT NOT NULL,
                    person TEXT,
                    score REAL,
                    runner_up TEXT,
                    runner_up_score REAL,
                    margin REAL,
                    ignore_score REAL,
                    det_score REAL,
                    face_px INTEGER,
                    quality REAL,
                    source TEXT,
                    FOREIGN KEY(event_id) REFERENCES events(event_id)
                );
                CREATE INDEX IF NOT EXISTS observations_event_idx
                    ON observations(event_id, id);
                CREATE TABLE IF NOT EXISTS entry_reviews (
                    camera TEXT NOT NULL, clip_id TEXT NOT NULL, start_ts REAL NOT NULL,
                    labels TEXT NOT NULL, PRIMARY KEY(camera, clip_id)
                );
                CREATE TABLE IF NOT EXISTS scenarios (
                    scenario_id TEXT PRIMARY KEY,
                    start_ts REAL NOT NULL,
                    end_ts REAL NOT NULL,
                    status TEXT NOT NULL,
                    person TEXT,
                    cameras TEXT NOT NULL,
                    event_count INTEGER NOT NULL DEFAULT 0,
                    updated_ts REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    event_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    available_ts REAL NOT NULL,
                    last_error TEXT,
                    updated_ts REAL NOT NULL,
                    PRIMARY KEY(event_id, kind)
                );
                CREATE TABLE IF NOT EXISTS review_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL,
                    previous_label TEXT,
                    new_label TEXT,
                    reviewer TEXT NOT NULL,
                    action TEXT NOT NULL DEFAULT 'label',
                    ts REAL NOT NULL,
                    FOREIGN KEY(event_id) REFERENCES events(event_id)
                );
                CREATE INDEX IF NOT EXISTS review_history_event_idx
                    ON review_history(event_id, id DESC);
                """
            )
            self._ensure_column(con, "observations", "quality", "REAL")
            self._ensure_column(con, "observations", "source", "TEXT")
            for column, declaration in (
                ("ground_truth", "TEXT"),
                ("ground_truth_ts", "REAL"),
                ("scenario_id", "TEXT"),
                ("ai_description", "TEXT"),
                ("ai_tags", "TEXT"),
                ("ai_embedding", "TEXT"),
                ("probable_person", "TEXT"),
                ("probable_score", "REAL"),
                ("ground_truth_by", "TEXT"),
                ("liveness_status", "TEXT"),
                ("liveness_score", "REAL"),
                ("occurrence", "TEXT"),
                ("recognition_ts", "REAL"),
                ("visit_event_id", "TEXT"),
                ("sighting_instance_id", "TEXT"),
                ("sighting_person_id", "TEXT"),
                ("sighting_camera_id", "TEXT"),
                ("sighting_at_us", "INTEGER"),
                ("sighting_binding_floor_us", "INTEGER"),
                ("sighting_repeat", "INTEGER"),     # 7.6.10: 1 when this visit already has a Camera Path entry
                ("sighting_last_us", "INTEGER"),    # 7.6.15: last clearly seen in this event; NULL: not known
                ("picture_ts", "REAL"),             # 7.6.10: when the picture of the recognition was taken
                ("better_picture_ts", "REAL"),      # and the clearer one that is kept for display
            ):
                self._ensure_column(con, "events", column, declaration)
            con.execute("""CREATE INDEX IF NOT EXISTS events_sightings
                ON events(sighting_instance_id, sighting_person_id, sighting_camera_id, sighting_at_us, event_id)
                WHERE sighting_at_us IS NOT NULL""")

            # 6.12.2: a visit's recognitions are found by the event that opened it.
            con.execute(
                "CREATE INDEX IF NOT EXISTS events_visit_idx ON events(visit_event_id, start_ts)"
            )
            con.execute("""CREATE INDEX IF NOT EXISTS events_wall_time
                           ON events(COALESCE(start_ts, updated_ts) DESC, event_id DESC)""")
            # 7.6.12: a person's deletion whose pictures or requests are not removed yet.
            con.execute("CREATE TABLE IF NOT EXISTS pending_deletions (event_id TEXT PRIMARY KEY, ts REAL NOT NULL)")
            for (event_id,) in con.execute("SELECT event_id FROM pending_deletions").fetchall():
                self._erase(event_id)

    def _erase(self, event_id: str):
        self._erased[event_id] = None
        while len(self._erased) > 20000:
            self._erased.popitem(last=False)

    def erased(self, event_id) -> bool:
        return event_id in self._erased

    @staticmethod
    def _ensure_column(con, table: str, column: str, declaration: str):
        existing = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def start_event(self, event_id: str, camera: str, start_ts: float | None):
        if event_id in self._erased:
            return
        now = time.time()
        with self._lock, self._connection() as con:
            con.execute(
                """
                INSERT INTO events(event_id, camera, start_ts, created_ts, updated_ts)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    camera=excluded.camera,
                    start_ts=COALESCE(events.start_ts, excluded.start_ts),
                    updated_ts=excluded.updated_ts
                WHERE events.status='processing'
                """,
                (event_id, camera, start_ts, now, now),
            )

    def discard_event(self, event_id: str) -> bool:
        """6.10.2: drop an event that never reached a face check (FaceID wake-up only).
        Only a row still in 'processing' is removed; a finalized result is never touched."""
        with self._lock, self._connection() as con:
            removed = con.execute(
                "DELETE FROM events WHERE event_id=? AND status='processing'", (event_id,)
            ).rowcount
            if removed:
                con.execute("DELETE FROM observations WHERE event_id=?", (event_id,))
                con.execute("DELETE FROM jobs WHERE event_id=?", (event_id,))
        if removed:
            self._remove_pictures(event_id)
        return bool(removed)

    @staticmethod
    def _finalized(con, event_id):
        row = con.execute("SELECT status FROM events WHERE event_id=?", (event_id,)).fetchone()
        return bool(row and row[0] != "processing")

    def was_finalized(self, event_id: str) -> bool:
        with self._lock, self._connection() as con:
            return self._finalized(con, event_id)

    def local_was_finalized(self, event_id: str, timeout: float = 0.25) -> bool:
        # Local trials are serialized by the camera's start lock and in-memory
        # replay guard. Read committed WAL history without queueing behind
        # unrelated image writes. A missing/unreadable DB must still raise.
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as con:
            return self._finalized(con, event_id)

    def mark_ended(self, event_id: str, end_ts: float):
        with self._lock, self._connection() as con:
            con.execute(
                "UPDATE events SET end_ts=?, updated_ts=? WHERE event_id=? "
                "AND status='processing'",
                (end_ts, time.time(), event_id),
            )

    def update_liveness(self, event_id: str, result: dict):
        with self._lock, self._connection() as con:
            con.execute(
                "UPDATE events SET liveness_status=?, liveness_score=?, updated_ts=? WHERE event_id=?",
                (result.get("state"), result.get("score"), time.time(), event_id),
            )

    def observation(
        self,
        event_id: str,
        attempt: int,
        status: str,
        *,
        person: str | None = None,
        score: float = 0.0,
        runner_up: str | None = None,
        runner_up_score: float = 0.0,
        margin: float = 0.0,
        ignore_score: float = 0.0,
        det_score: float = 0.0,
        face_px: int = 0,
        quality: float = 0.0,
        source: str = "snapshot",
        ts: float | None = None,
    ):
        if event_id in self._erased:
            return
        with self._lock, self._connection() as con:
            con.execute(
                """
                INSERT INTO observations(
                    event_id, attempt, ts, status, person, score, runner_up,
                    runner_up_score, margin, ignore_score, det_score, face_px,
                    quality, source
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    attempt,
                    time.time() if ts is None else ts,
                    status,
                    person,
                    score,
                    runner_up,
                    runner_up_score,
                    margin,
                    ignore_score,
                    det_score,
                    face_px,
                    quality,
                    source,
                ),
            )

    def finalize(
        self,
        event_id: str,
        status: str,
        *,
        end_ts: float | None = None,
        person: str | None = None,
        score: float = 0.0,
        margin: float = 0.0,
        confirmations: int = 0,
        occurrence: str | None = None,
        recognition_ts: float | None = None,
        visit_event_id: str | None = None,
        sighting=None,
        sighting_repeat: bool | None = None,
        picture_ts: float | None = None,
    ):
        with self._lock, self._connection() as con:
            if sighting is not None:
                con.execute('''UPDATE events SET sighting_instance_id=?, sighting_person_id=?,
                               sighting_camera_id=?, sighting_at_us=?, sighting_binding_floor_us=?
                               WHERE event_id=? AND status='processing' AND sighting_at_us IS NULL''',
                            (*sighting, event_id))
            con.execute(
                """
                UPDATE events SET end_ts=?, status=?, person=?, score=?, margin=?,
                    confirmations=?, occurrence=?, updated_ts=?,
                    recognition_ts=COALESCE(recognition_ts, ?),
                    visit_event_id=COALESCE(?, visit_event_id),
                    sighting_repeat=COALESCE(?, sighting_repeat), picture_ts=COALESCE(?, picture_ts),
                    sighting_at_us=CASE WHEN status='processing' OR (status=? AND person IS ?)
                                        THEN sighting_at_us END
                WHERE event_id=?
                """,
                (
                    end_ts,
                    status,
                    person,
                    score,
                    margin,
                    confirmations,
                    occurrence,
                    time.time(),
                    recognition_ts,
                    visit_event_id,
                    sighting_repeat,
                    picture_ts,
                    status,
                    person,
                    event_id,
                ),
            )

    def attach_sighting(self, event_id: str, person: str, sighting, repeat: bool | None = None) -> bool:
        """Add the Access1 sighting to a recognition once its liveness is confirmed (once)."""
        with self._lock, self._connection() as con:
            cursor = con.execute('''UPDATE events SET sighting_instance_id=?, sighting_person_id=?,
                                    sighting_camera_id=?, sighting_at_us=?, sighting_binding_floor_us=?,
                                    sighting_repeat=?
                                    WHERE event_id=? AND status='recognized' AND person IS ?
                                      AND sighting_at_us IS NULL''',
                                 (*sighting, repeat, event_id, person))
            return cursor.rowcount == 1

    def sighting_left(self, event_id: str, last_us: int):
        """7.6.15: the person of this event left; `last_us` is when they were last clearly seen (0: not
        again after the recognition). Kept apart, so it may be written before the recognition is."""
        with self._lock, self._connection() as con:
            con.execute("UPDATE events SET sighting_last_us=? WHERE event_id=?", (last_us, event_id))

    def entry_review_data(self, camera, after, before, keys):
        """One read-only snapshot, independent of the history writer and gallery."""
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            labels = {row["clip_id"]: row["labels"].split(",") for row in con.execute(
                f"SELECT clip_id, labels FROM entry_reviews WHERE camera=? AND clip_id IN "
                f"({','.join('?' for _ in keys)})", (camera, *keys))}
            # Match the first confirmation, not the start of a long-lived track.
            # No proposed identities and no later manual corrections as predictions.
            rows = con.execute("""
                SELECT event_id, status, CASE WHEN status='recognized' THEN person END person,
                       CASE WHEN status='recognized' THEN COALESCE(recognition_ts,
                          (SELECT ts FROM observations WHERE event_id=events.event_id
                           AND status='recognized' ORDER BY id LIMIT 1), start_ts)
                       ELSE start_ts END ts
                FROM events WHERE camera=? AND COALESCE(start_ts,updated_ts) < ?
                  AND (COALESCE(start_ts,updated_ts) >= ? OR end_ts >= ? OR end_ts IS NULL)
                  AND status NOT IN ('ignored','processing')
                """, (camera, before, after, after))
            return labels, sorted((dict(row) for row in rows if row["ts"] is not None
                                   and after <= row["ts"] < before), key=lambda r: r["ts"])

    def save_entry_review(self, camera, clip_id, start_ts, labels):
        """Only outcome labels. Never feed the access, learning or recognition paths."""
        with self._lock, self._connection() as con:
            if labels:
                con.execute("INSERT OR REPLACE INTO entry_reviews(camera,clip_id,start_ts,labels) "
                            "VALUES(?,?,?,?)", (camera, clip_id, start_ts, ",".join(labels)))
            else:
                con.execute("DELETE FROM entry_reviews WHERE camera=? AND clip_id=?", (camera, clip_id))

    def prune(self, retention_days: int):
        if retention_days <= 0:
            return
        cutoff = time.time() - retention_days * 86400
        with self._lock, self._connection() as con:
            con.execute(
                """
                DELETE FROM jobs
                WHERE event_id IN (
                    SELECT event_id FROM events
                    WHERE status!='processing' AND updated_ts < ?
                )
                """,
                (cutoff,),
            )
            con.execute(
                """
                DELETE FROM observations
                WHERE event_id IN (
                    SELECT event_id FROM events
                    WHERE status!='processing' AND updated_ts < ?
                )
                """,
                (cutoff,),
            )
            con.execute(
                "DELETE FROM events WHERE status!='processing' AND updated_ts < ?",
                (cutoff,),
            )
            con.execute("DELETE FROM scenarios WHERE end_ts < ?", (cutoff,))
            con.execute("DELETE FROM entry_reviews WHERE start_ts < ?", (cutoff,))
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='recognition_alerts'").fetchone():
                con.execute("DELETE FROM recognition_alerts WHERE ts < ?", (cutoff,))
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='face_samples'").fetchone():
                con.execute("DELETE FROM face_samples WHERE event_id NOT IN (SELECT event_id FROM events)")
                con.execute("DELETE FROM face_indexed WHERE event_id NOT IN (SELECT event_id FROM events)")
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='face_scan_attempts'").fetchone():
                con.execute("DELETE FROM face_scan_attempts WHERE event_id NOT IN (SELECT event_id FROM events)")
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='access1_attempts'").fetchone():
                con.execute("DELETE FROM access1_attempts WHERE ts < ?", (cutoff,))
        journal = getattr(self, "request_journal", None)
        if journal is not None:
            journal.prune(cutoff)
        alert_cleanup = getattr(self, "_alert_cleanup", None)
        if alert_cleanup:
            alert_cleanup()
        self.prune_face_evidence()
        for image in self.evidence_dir.glob("*.jpg"):
            try:
                if image.stat().st_mtime < cutoff:
                    image.unlink()
            except OSError:
                pass

    def recent(
        self, limit: int = 100, status: str | None = None,
        include_presence_updates: bool = False,
    ):
        sql = f"""
            SELECT event_id, camera, start_ts, end_ts, status, person, score,
                   margin, confirmations, updated_ts, ground_truth, scenario_id,
                   ai_description, ai_tags, probable_person, probable_score,
                   liveness_status, liveness_score, occurrence, visit_event_id,
                   {_VISIT_COLUMNS}
            FROM events
        """
        clauses, params = [], []
        if not include_presence_updates:
            clauses.append(_visit_visible())
        if status:
            clauses.append("status=?")
            params.append(status)
        if clauses:
            sql += f" WHERE {' AND '.join(clauses)}"
        sql += " ORDER BY updated_ts DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute(sql, params).fetchall()]

    def search_events(
        self, *, limit: int = 100, offset: int = 0,
        status: str | None = None, person: str | None = None,
        camera: str | None = None, date_from: float | None = None,
        date_to: float | None = None, query: str | None = None,
        include_presence_updates: bool = False,
        confirmed_identity: bool = False, identity_names: list[str] | None = None,
        wall: bool = False, passages: bool = False, timeline: bool = False,
        before_ts: float | None = None, before_id: str | None = None,
    ):
        # Dashboard filters describe confirmed people, not recognition candidates.
        identity = "CASE WHEN ground_truth IS NOT NULL THEN NULLIF(ground_truth, '__unknown__') WHEN status='recognized' THEN person END"
        clauses, params = [], []
        if timeline:
            # One marker per observation, including repeats within a visit. A
            # rejected candidate must never become a personal timeline entry.
            wall = include_presence_updates = True
        if wall:
            confirmed_identity = True
            visible = "status IN ('recognized','unknown','ambiguous') OR ground_truth IS NOT NULL"
            if timeline:
                visible += " OR status IN ('spoof_suspected','liveness_unconfirmed')"
            clauses.append(f"({visible})")
        if not include_presence_updates:
            clauses.append(_visit_visible(date_to is not None, passages=passages))
            if date_to is not None:
                params.append(float(date_to))
                if passages:
                    params.append(float(date_to))
        if confirmed_identity and status == "recognized":
            clauses.append(f"({identity}) IS NOT NULL")
        elif confirmed_identity and status == "unknown":
            clauses.append(f"({identity}) IS NULL AND (ground_truth='__unknown__' OR status IN ('unknown','ambiguous'))")
        elif status:
            clauses.append("status=?")
            params.append(status)
        if person:
            if confirmed_identity:
                clauses.append(f"({identity})=?")
                params.append(person)
            else:
                clauses.append("(person=? OR probable_person=? OR ground_truth=?)")
                params.extend((person, person, person))
        if identity_names is not None:
            placeholders = ','.join('?' for _ in identity_names)
            clauses.append(f"({identity}) IN ({placeholders})" if identity_names else "0")
            params.extend(identity_names)
        if camera:
            clauses.append("camera=?")
            params.append(camera)
        if date_from is not None:
            clauses.append("COALESCE(start_ts, updated_ts)>=?")
            params.append(float(date_from))
        if date_to is not None:
            clauses.append("COALESCE(start_ts, updated_ts)<?" if timeline else "COALESCE(start_ts, updated_ts)<=?")
            params.append(float(date_to))
        if timeline and before_ts is not None:
            clauses.append("(COALESCE(start_ts, updated_ts), event_id) < (?, ?)")
            params.extend((before_ts, before_id))
        if query:
            like = f"%{query.strip()}%"
            if confirmed_identity:
                clauses.append(f"({identity}) LIKE ?")
                params.append(like)
            else:
                clauses.append(
                    "(camera LIKE ? OR person LIKE ? OR probable_person LIKE ? "
                    "OR ai_description LIKE ? OR ai_tags LIKE ?)"
                )
                params.extend((like, like, like, like, like))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        if wall:
            # Never send a proposed identity or the score of a corrected match.
            size = max(1, min(int(limit), 500 if timeline else 60))
            extra = ("liveness_status, CASE WHEN status IN ('spoof_suspected','liveness_unconfirmed') THEN status END AS blocked"
                     if timeline else f"liveness_status, confirmations, occurrence, visit_event_id, {_VISIT_COUNT}")
            # A single WAL snapshot needs no application write lock. Even a
            # rarely seen person's history must not queue a recognition.
            with self._connection() as con:
                con.row_factory = sqlite3.Row
                rows = con.execute(f"""SELECT event_id, camera, start_ts, updated_ts,
                          ({identity}) AS person,
                          CASE WHEN status='recognized' AND person=({identity}) THEN score END AS score,
                          CASE WHEN ground_truth IS NOT NULL THEN 1 ELSE 0 END AS verified,
                          {extra}
                          FROM events{where}
                          ORDER BY COALESCE(start_ts,updated_ts) DESC, event_id DESC
                          LIMIT ? OFFSET ?""", [*params, size + 1, max(0, int(offset))]).fetchall()
            return {"events": [dict(row) for row in rows[:size]], "more": len(rows) > size}
        columns = """
            event_id, camera, start_ts, end_ts, status, person, score, margin,
            confirmations, updated_ts, ground_truth, ground_truth_ts,
            ground_truth_by, scenario_id, ai_description, ai_tags,
            probable_person, probable_score, liveness_status, liveness_score,
            occurrence, visit_event_id, """ + _VISIT_COLUMNS
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            total = con.execute(
                f"SELECT COUNT(*) FROM events{where}", params
            ).fetchone()[0]
            rows = con.execute(
                f"SELECT {columns} FROM events{where} "
                "ORDER BY COALESCE(start_ts, updated_ts) DESC LIMIT ? OFFSET ?",
                [*params, max(1, min(int(limit), 500)), max(0, int(offset))],
            ).fetchall()
            cameras = [
                row[0] for row in con.execute(
                    "SELECT DISTINCT camera FROM events ORDER BY camera"
                ).fetchall()
            ]
        return {"events": [dict(row) for row in rows], "total": total,
                "cameras": cameras}

    def context_events(self, limit: int = 500):
        import json

        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                """
                SELECT event_id, camera, start_ts, end_ts, status, person, score,
                       margin, confirmations, ground_truth, scenario_id,
                       ai_description, ai_tags, ai_embedding, probable_person,
                       probable_score
                FROM events WHERE status!='processing'
                ORDER BY updated_ts DESC LIMIT ?
                """,
                (max(1, min(int(limit), 2000)),),
            ).fetchall()
        out = []
        for raw in rows:
            row = dict(raw)
            try:
                row["ai_tags"] = json.loads(row.get("ai_tags") or "[]")
            except (TypeError, json.JSONDecodeError):
                row["ai_tags"] = []
            try:
                row["_embedding"] = json.loads(row.pop("ai_embedding") or "null")
            except (TypeError, json.JSONDecodeError):
                row["_embedding"] = None
            out.append(row)
        return out

    def trim_observations(self, event_id: str, *, keep: int = 64):
        """Bound diagnostic detail for a face sighting that can remain open all day."""
        with self._lock, self._connection() as con:
            con.execute(
                "DELETE FROM observations WHERE event_id=? AND id NOT IN "
                "(SELECT id FROM observations WHERE event_id=? ORDER BY id DESC LIMIT ?)",
                (event_id, event_id, max(1, int(keep))),
            )

    def event_exists(self, event_id: str) -> bool:
        """Check image access without loading the event's observation history."""
        with self._connection() as con:
            return con.execute(
                "SELECT 1 FROM events WHERE event_id=?", (event_id,)
            ).fetchone() is not None

    def event_metadata(self, event_id: str) -> dict | None:
        """Read media timing and state without loading the observation history."""
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            event = con.execute(
                "SELECT event_id, camera, start_ts, end_ts, status, recognition_ts, picture_ts "
                "FROM events WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if event is None:
                return None
            result = dict(event)
            # Long native tracks can be confirmed well after the first minute.
            # The indexed observation time is a playback hint only. Never write
            # it back as a recognition, capture timestamp or access proof.
            if (event_id.startswith("native-") and result["status"] == "recognized"
                    and result["recognition_ts"] is None and result["picture_ts"] is None
                    and isinstance(result["start_ts"], (int, float))):
                start = result["start_ts"]
                end = result["end_ts"] if result["end_ts"] is not None else time.time()
                if isinstance(end, (int, float)) and end - start > 60:
                    row = con.execute(
                        "SELECT ts FROM observations WHERE event_id=? AND status='recognized' "
                        "AND ts BETWEEN ? AND ? ORDER BY id LIMIT 1", (event_id, start, end)
                    ).fetchone()
                    if row is not None:
                        result["playback_ts"] = row["ts"]
            return result

    def visit_events(self, event_id: str):
        """Exact siblings only. Never infer door results by name or by time."""
        with self._connection() as con:
            return [row[0] for row in con.execute(f"""
                SELECT n.event_id FROM events JOIN events n ON {_SAME_VISIT}
                WHERE events.event_id=? AND events.visit_event_id!='' AND {_visit_member('events')}
                ORDER BY n.start_ts, n.event_id
            """, (event_id,))] or [event_id]

    def event_detail(self, event_id: str):
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            event = con.execute(
                "SELECT * FROM events WHERE event_id=?", (event_id,)
            ).fetchone()
            if event is None:
                return None
            observations = con.execute(
                """
                SELECT attempt, ts, status, person, score, runner_up,
                       runner_up_score, margin, ignore_score, det_score, face_px,
                       quality, source
                FROM observations WHERE event_id=? ORDER BY id
                """,
                (event_id,),
            ).fetchall()
            return {
                "event": dict(event),
                "observations": [dict(row) for row in observations],
            }

    def set_ground_truth(
        self, event_id: str, label: str, reviewer: str = "operator",
        action: str = "label",
    ) -> bool:
        now = time.time()
        with self._lock, self._connection() as con:
            previous = con.execute(
                "SELECT ground_truth FROM events WHERE event_id=? "
                "AND status!='processing'", (event_id,)
            ).fetchone()
            if previous is None:
                return False
            cur = con.execute(
                "UPDATE events SET ground_truth=?, ground_truth_ts=?, "
                "ground_truth_by=?, updated_ts=? "
                "WHERE event_id=? AND status!='processing'",
                (label, now, reviewer[:80], now, event_id),
            )
            if cur.rowcount:
                con.execute(
                    "INSERT INTO review_history(event_id, previous_label, "
                    "new_label, reviewer, action, ts) VALUES(?, ?, ?, ?, ?, ?)",
                    (event_id, previous[0], label, reviewer[:80], action, now),
                )
            return cur.rowcount > 0

    def undo_ground_truth(self, event_id: str, reviewer: str = "operator"):
        with self._lock, self._connection() as con:
            row = con.execute(
                "SELECT previous_label, new_label FROM review_history "
                "WHERE event_id=? ORDER BY id DESC LIMIT 1", (event_id,)
            ).fetchone()
        if row is None:
            return None
        previous = row[0]
        if previous is None:
            now = time.time()
            with self._lock, self._connection() as con:
                con.execute(
                    "UPDATE events SET ground_truth=NULL, ground_truth_ts=?, "
                    "ground_truth_by=?, updated_ts=? WHERE event_id=?",
                    (now, reviewer[:80], now, event_id),
                )
                con.execute(
                    "INSERT INTO review_history(event_id, previous_label, "
                    "new_label, reviewer, action, ts) VALUES(?, ?, NULL, ?, ?, ?)",
                    (event_id, row[1], reviewer[:80], "undo", now),
                )
            return ""
        self.set_ground_truth(event_id, previous, reviewer, action="undo")
        return previous

    def person_profile(
        self, person: str, limit: int = 100,
        timezone_name: str | None = None,
        timezone_offset_minutes: int | None = None,
    ):
        from collections import Counter
        from datetime import datetime, timedelta, timezone as datetime_timezone
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            tzinfo = (
                datetime_timezone.utc if timezone_name == "UTC"
                else ZoneInfo(timezone_name) if timezone_name
                else datetime.now().astimezone().tzinfo
            )
        except (ZoneInfoNotFoundError, ValueError):
            tzinfo = (
                datetime_timezone(timedelta(minutes=timezone_offset_minutes))
                if timezone_offset_minutes is not None
                else datetime.now().astimezone().tzinfo
            )
        result = self.search_events(person=person, limit=limit)
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            recognition_times = con.execute(
                "SELECT start_ts FROM events WHERE status='recognized' "
                "AND COALESCE(occurrence,'')!='presence_update' "
                "AND person=? AND start_ts IS NOT NULL",
                (person,),
            ).fetchall()
            verified = con.execute(
                "SELECT COUNT(*) total, "
                "SUM(CASE WHEN ground_truth=person THEN 1 ELSE 0 END) correct "
                "FROM events WHERE person=? AND ground_truth IS NOT NULL",
                (person,),
            ).fetchone()
            weak = con.execute(
                "SELECT event_id, camera, start_ts, score, margin, status "
                "FROM events WHERE (person=? OR probable_person=?) "
                "AND (score<0.6 OR status='ambiguous') "
                "ORDER BY start_ts DESC LIMIT 20", (person, person)
            ).fetchall()
        hourly_counts = Counter()
        daily_counts = Counter()
        cutoff = time.time() - 30 * 86400
        for row in recognition_times:
            timestamp = float(row["start_ts"])
            local_time = datetime.fromtimestamp(timestamp, tzinfo)
            hourly_counts[local_time.hour] += 1
            if timestamp >= cutoff:
                daily_counts[local_time.date().isoformat()] += 1
        stats = self.person_statistics().get(person, {})
        total = int(verified["total"] or 0)
        correct = int(verified["correct"] or 0)
        return {
            "person": person, "statistics": stats,
            "events": result["events"],
            "hourly": [
                {"hour": hour, "count": hourly_counts.get(hour, 0)}
                for hour in range(24)
            ],
            "daily": [
                {"day": day, "count": count}
                for day, count in sorted(daily_counts.items())
            ],
            "verified": {"total": total, "correct": correct,
                         "accuracy": correct / total if total else None},
            "weak_events": [dict(row) for row in weak],
        }

    def system_report(self):
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                """
                SELECT camera, COUNT(*) events,
                  SUM(CASE WHEN status='recognized' THEN 1 ELSE 0 END) recognized,
                  SUM(CASE WHEN status='no_face' THEN 1 ELSE 0 END) no_face,
                  SUM(CASE WHEN status IN ('unknown','ambiguous') THEN 1 ELSE 0 END) review,
                  AVG(CASE WHEN score>0 THEN score END) avg_score
                FROM events WHERE status!='processing' AND start_ts>=?
                  AND COALESCE(occurrence,'')!='presence_update'
                GROUP BY camera ORDER BY events DESC
                """, (time.time() - 7 * 86400,)
            ).fetchall()
        cameras = []
        for raw in rows:
            row = dict(raw)
            events = max(1, int(row["events"]))
            row["no_face_rate"] = int(row["no_face"] or 0) / events
            row["review_rate"] = int(row["review"] or 0) / events
            row["avg_score"] = float(row["avg_score"] or 0)
            row["level"] = (
                "warning" if row["no_face_rate"] > 0.55
                or row["review_rate"] > 0.45 else "good"
            )
            cameras.append(row)
        return {"window_days": 7, "cameras": cameras}

    def recognized_timeline(
        self, *, person: str | None = None, after_ts: float = 0
    ) -> list[dict]:
        """Chronological recognized events used to derive visits, not raw frame counts."""
        where = ["status='recognized'", "person IS NOT NULL", "start_ts>=?",
                 "COALESCE(occurrence,'')!='presence_update'"]
        params: list = [float(after_ts)]
        if person:
            where.append("person=?")
            params.append(person)
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            return [dict(row) for row in con.execute(
                "SELECT event_id, camera, start_ts, end_ts, person, score, margin, "
                "confirmations FROM events WHERE " + " AND ".join(where)
                + " ORDER BY start_ts ASC",
                params,
            ).fetchall()]

    def camera_funnels(self, days: int = 7) -> list[dict]:
        """One row per camera showing where the recognition pipeline loses events."""
        cutoff = time.time() - max(1, min(int(days), 90)) * 86400
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                """
                WITH observation_summary AS (
                  SELECT event_id, MAX(COALESCE(face_px,0)) face_px,
                         MAX(COALESCE(quality,0)) quality
                  FROM observations GROUP BY event_id
                )
                SELECT e.camera, COUNT(*) events,
                  SUM(CASE WHEN o.face_px>0 THEN 1 ELSE 0 END) face_detected,
                  SUM(CASE WHEN o.face_px>0 AND o.quality>=0.35
                           THEN 1 ELSE 0 END) usable_face,
                  SUM(CASE WHEN e.status='recognized' THEN 1 ELSE 0 END) recognized,
                  SUM(CASE WHEN e.status IN ('unknown','ambiguous') THEN 1 ELSE 0 END) review,
                  SUM(CASE WHEN e.status='no_face' THEN 1 ELSE 0 END) no_face,
                  AVG(CASE WHEN o.face_px>0 THEN o.face_px END) avg_face_px,
                  MAX(CASE WHEN o.face_px>0 THEN o.face_px END) max_face_px,
                  AVG(CASE WHEN o.quality>0 THEN o.quality END) avg_quality
                FROM events e LEFT JOIN observation_summary o ON o.event_id=e.event_id
                WHERE e.status!='processing' AND e.start_ts>=?
                  AND COALESCE(e.occurrence,'')!='presence_update'
                GROUP BY e.camera ORDER BY events DESC
                """, (cutoff,)
            ).fetchall()
        result = []
        for raw in rows:
            row = dict(raw)
            for key in ("events", "face_detected", "usable_face", "recognized", "review", "no_face"):
                row[key] = int(row.get(key) or 0)
            row["avg_face_px"] = round(float(row.get("avg_face_px") or 0), 1)
            row["max_face_px"] = int(row.get("max_face_px") or 0)
            row["avg_quality"] = round(float(row.get("avg_quality") or 0), 3)
            result.append(row)
        return result

    def camera_samples(self, camera: str, limit: int = 24) -> list[dict]:
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                """
                SELECT e.event_id, e.start_ts, e.status, e.person, e.score,
                       MAX(COALESCE(o.face_px,0)) face_px,
                       MAX(COALESCE(o.quality,0)) quality
                FROM events e LEFT JOIN observations o ON o.event_id=e.event_id
                WHERE e.camera=? AND e.status!='processing'
                GROUP BY e.event_id ORDER BY e.start_ts DESC LIMIT ?
                """, (camera, max(1, min(int(limit), 100)))
            ).fetchall()
        return [dict(row) for row in rows]

    def prune_evidence(
        self, known_days: int, unknown_days: int,
        known_max: int = 300, unknown_max: int = 300,
    ) -> int:
        """Bound evidence by age and count without deleting event metadata."""
        with self._retention_lock:
            self.evidence_known_days = int(known_days)
            self.evidence_unknown_days = int(unknown_days)
            self.evidence_known_max = max(0, int(known_max))
            self.evidence_unknown_max = max(0, int(unknown_max))
            return self._prune_current()

    def _prune_current(self):
        # Never restore the limits that happened to apply when a sweep was queued.
        with self._retention_lock:
            return self._prune_event_images() + self.prune_face_evidence()

    def _prune_event_images(self):
        images = {path.stem for path in self.evidence_dir.glob("*.jpg") if path.is_file()}
        if not images:
            return 0
        now = time.time()
        removed = 0
        # Independent WAL read, not the history/Access1 write mutex.
        with self._connection() as con:
            rows = con.execute(
                "SELECT event_id, status, updated_ts FROM events "
                "WHERE status!='processing' ORDER BY updated_ts DESC"
            ).fetchall()
        kept = {"known": 0, "unknown": 0}
        for event_id, status, updated_ts in rows:
            kind = "known" if status == "recognized" else "unknown"
            days = self.evidence_known_days if kind == "known" else self.evidence_unknown_days
            maximum = self.evidence_known_max if kind == "known" else self.evidence_unknown_max
            if hashlib.sha256(event_id.encode("utf-8")).hexdigest() not in images:
                continue
            kept[kind] += 1
            expired = days > 0 and float(updated_ts or now) < now - days * 86400
            over_cap = maximum == 0 or kept[kind] > maximum
            if expired or over_cap:
                try:
                    self._remove_pictures(event_id)
                    removed += 1
                except OSError:
                    pass
        return removed

    def prune_face_evidence(self) -> int:
        """Apply the same configured evidence policy to indexed face crops."""
        with self._retention_lock:
            return self._prune_search_images()

    def _prune_search_images(self):
        # Usually only hundreds of images survive, while the vector table
        # holds months of history. Query its primary key for this snapshot
        # only. Never unlink a new sample that arrived after the query.
        root = self.path.parent / "face_search_images"
        images = {path.stem: path for path in root.glob("*.jpg") if path.is_file()}
        if not images:
            return 0
        ids, rows = list(images), []
        with self._connection() as con:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='face_samples'").fetchone():
                return 0
            for start in range(0, len(ids), 400):
                chunk = ids[start:start + 400]
                marks = ",".join("?" for _ in chunk)
                rows.extend(con.execute(
                    "SELECT s.sample_id,e.status,e.updated_ts,s.created_ts,s.rowid "
                    "FROM face_samples s JOIN events e ON e.event_id=s.event_id "
                    f"WHERE s.sample_id IN ({marks})", chunk))
        rows.sort(key=lambda row: (-row[2], -row[3], row[4]))
        kept = {"known":0,"unknown":0}
        now = time.time()
        for sample_id, status, updated_ts, _, _ in rows:
            kind = "known" if status == "recognized" else "unknown"
            days = self.evidence_known_days if kind == "known" else self.evidence_unknown_days
            maximum = self.evidence_known_max if kind == "known" else self.evidence_unknown_max
            if (days <= 0 or updated_ts >= now-days*86400) and maximum > 0 and kept[kind] < maximum:
                images.pop(sample_id)
                kept[kind] += 1
        removed = 0
        for path in images.values():
            try:
                with self._evidence_lock:
                    path.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        return removed

    def delete_person_history(self, person: str) -> int:
        """7.6.13: the events are marked before anything is removed, so a write that is under way
        finds the mark; when the deletion itself fails they are ordinary events again."""
        marked = []
        try:
            return self._delete_person_history(person, marked)
        except Exception:
            for event_id in marked:
                self._erased.pop(event_id, None)
            raise

    def _delete_person_history(self, person: str, marked: list) -> int:
        with self._lock, self._connection() as con:
            has_alerts = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='recognition_alerts'").fetchone()
            if has_alerts:
                con.execute("DELETE FROM recognition_alerts WHERE person=?", (person,))
            event_ids = [
                row[0] for row in con.execute(
                    "SELECT event_id FROM events WHERE person=? "
                    "OR probable_person=? OR ground_truth=?", (person, person, person)
                ).fetchall()
            ]
            marked.extend(event_ids)
            for event_id in event_ids:
                self._erase(event_id)
            for event_id in event_ids:
                if has_alerts:
                    con.execute("DELETE FROM recognition_alerts WHERE event_id=?", (event_id,))
                if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='access1_attempts'").fetchone():
                    con.execute("DELETE FROM access1_attempts WHERE face_event_id=?", (event_id,))
                if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='face_samples'").fetchone():
                    for (sample_id,) in con.execute("SELECT sample_id FROM face_samples WHERE event_id=?", (event_id,)).fetchall():
                        with self._evidence_lock:
                            (self.path.parent / "face_search_images" / f"{sample_id}.jpg").unlink(missing_ok=True)
                    con.execute("DELETE FROM face_samples WHERE event_id=?", (event_id,))
                    con.execute("DELETE FROM face_indexed WHERE event_id=?", (event_id,))
                if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='face_scan_attempts'").fetchone():
                    con.execute("DELETE FROM face_scan_attempts WHERE event_id=?", (event_id,))
                con.execute("DELETE FROM review_history WHERE event_id=?", (event_id,))
                con.execute("DELETE FROM observations WHERE event_id=?", (event_id,))
                con.execute("DELETE FROM jobs WHERE event_id=?", (event_id,))
                con.execute("DELETE FROM events WHERE event_id=?", (event_id,))
                # 7.6.12: kept with the deletion itself, so the clean-up below resumes after a failure.
                con.execute("INSERT OR IGNORE INTO pending_deletions VALUES(?, ?)", (event_id, time.time()))
        marked.clear()      # committed: the marks stay
        alert_cleanup = getattr(self, "_alert_cleanup", None)
        if alert_cleanup:
            alert_cleanup()
        self.resume_deletions(event_ids)
        return len(event_ids)

    def resume_deletions(self, event_ids=None) -> int:
        """Remove the pictures and Access1 requests of deleted events, then their marks. A busy
        request journal leaves the marks for the next try (start-up, or the journal coming back)."""
        if event_ids is None:
            with self._connection() as con:
                event_ids = [row[0] for row in con.execute("SELECT event_id FROM pending_deletions")]
        if not event_ids:
            return 0
        for event_id in event_ids:
            self._remove_pictures(event_id)
        journal = getattr(self, "request_journal", None)
        if journal is not None:
            if not journal.ready:
                return 0
            try:
                journal.delete_events(event_ids)
            except Exception:
                log.warning("Deleted history: %d Access1 requests are removed later", len(event_ids))
                return 0
        with self._lock, self._connection() as con:
            con.executemany("DELETE FROM pending_deletions WHERE event_id=?", [(e,) for e in event_ids])
        return len(event_ids)

    def person_statistics(self):
        now = time.time()
        # Operator review takes precedence over the original recognition.
        identities = """
            SELECT rowid AS event_rowid, camera, score, event_id, start_ts,
                   occurrence, COALESCE(ground_truth, person) AS identity FROM events
            WHERE (ground_truth IS NOT NULL AND ground_truth != '__unknown__')
               OR (ground_truth IS NULL AND status='recognized' AND person IS NOT NULL)
        """
        with self._connection() as con:
            con.row_factory = sqlite3.Row
            # Keep all three reads consistent while WAL permits recognition writes.
            con.execute("BEGIN")
            totals = con.execute(
                f"""
                WITH identified AS ({identities})
                SELECT identity AS person, COUNT(*) AS appearances, AVG(score) AS avg_score,
                       MAX(start_ts) AS last_seen,
                       SUM(CASE WHEN date(start_ts, 'unixepoch', 'localtime')
                                      = date('now', 'localtime')
                                THEN 1 ELSE 0 END) AS today,
                       SUM(CASE WHEN start_ts>=? THEN 1 ELSE 0 END) AS last_7_days,
                       SUM(CASE WHEN start_ts>=? THEN 1 ELSE 0 END) AS last_30_days
                FROM identified
                WHERE COALESCE(occurrence,'')!='presence_update'
                GROUP BY identity
                """,
                (now - 7 * 86400, now - 30 * 86400),
            ).fetchall()
            latest = {
                row["identity"]: row for row in con.execute(
                    f"""
                    WITH identified AS ({identities}), ranked AS (
                        SELECT *, ROW_NUMBER() OVER (
                            PARTITION BY identity ORDER BY start_ts DESC, event_rowid
                        ) AS position FROM identified
                    )
                    SELECT identity, camera, score, event_id, start_ts FROM ranked
                    WHERE position=1
                    """
                ).fetchall()
            }
            cameras_by_person = {}
            for camera in con.execute(
                f"""
                WITH identified AS ({identities})
                SELECT identity, camera, COUNT(*) AS count FROM identified
                WHERE COALESCE(occurrence,'')!='presence_update'
                GROUP BY identity, camera ORDER BY identity, count DESC, camera
                """
            ).fetchall():
                cameras_by_person.setdefault(camera["identity"], []).append({
                    "camera": camera["camera"], "count": camera["count"],
                })
        result = {}
        totals_by_person = {row["person"]: dict(row) for row in totals}
        # Retained quiet sightings still establish a location even if the arrival
        # was pruned or corrected. They never inflate visit/appearance totals.
        for person, last in latest.items():
            row = totals_by_person.get(person, {
                "person": person, "appearances": 0, "avg_score": 0,
                "last_seen": None, "today": 0, "last_7_days": 0, "last_30_days": 0,
            })
            cameras = cameras_by_person.get(row["person"], [])
            result[row["person"]] = {
                **row,
                "avg_score": round(float(row["avg_score"] or 0), 4),
                "last_seen": last["start_ts"] if last else row["last_seen"],
                "last_camera": last["camera"] if last else None,
                "last_score": float(last["score"] or 0) if last else 0.0,
                "last_event_id": last["event_id"] if last else None,
                "top_camera": cameras[0]["camera"] if cameras else None,
                "cameras": cameras,
            }
        return result

    def dashboard_summary(self):
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                """
                SELECT status, COUNT(*) AS count FROM events
                WHERE date(start_ts, 'unixepoch', 'localtime')
                      = date('now', 'localtime')
                  AND COALESCE(occurrence,'')!='presence_update'
                GROUP BY status
                """
            ).fetchall()
        counts = {row["status"]: row["count"] for row in rows}
        return {
            "events_24h": sum(counts.values()),
            "recognized_24h": counts.get("recognized", 0),
            "needs_review_24h": (
                counts.get("unknown", 0) + counts.get("ambiguous", 0)
            ),
            "no_face_24h": counts.get("no_face", 0),
            "processing": counts.get("processing", 0),
        }

    def traffic_events(self, *, after_ts: float, limit: int = 10000) -> list[dict]:
        """Anonymous person-event facts for zone traffic analytics."""
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                "SELECT event_id, camera, start_ts, end_ts, status FROM events "
                "WHERE start_ts>=? AND status!='processing' "
                "AND COALESCE(occurrence,'')!='presence_update' ORDER BY start_ts LIMIT ?",
                (float(after_ts), max(1, min(int(limit), 100000))),
            ).fetchall()
        return [dict(row) for row in rows]

    def labeled_events(self):
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            events = con.execute(
                "SELECT * FROM events WHERE ground_truth IS NOT NULL ORDER BY start_ts"
            ).fetchall()
            out = []
            for event in events:
                observations = con.execute(
                    """
                    SELECT status, person, score, runner_up, runner_up_score,
                           margin, quality, source
                    FROM observations WHERE event_id=? ORDER BY id
                    """,
                    (event["event_id"],),
                ).fetchall()
                out.append({
                    "event": dict(event),
                    "observations": [dict(row) for row in observations],
                })
            return out

    def update_context(
        self, event_id: str, *, description: str | None = None,
        tags: list[str] | None = None, embedding: list[float] | None = None,
        probable_person: str | None = None, probable_score: float | None = None,
    ):
        import json

        with self._lock, self._connection() as con:
            con.execute(
                """
                UPDATE events SET
                    ai_description=COALESCE(?, ai_description),
                    ai_tags=COALESCE(?, ai_tags),
                    ai_embedding=COALESCE(?, ai_embedding),
                    probable_person=COALESCE(?, probable_person),
                    probable_score=COALESCE(?, probable_score),
                    updated_ts=?
                WHERE event_id=?
                """,
                (
                    description,
                    json.dumps(tags, ensure_ascii=False) if tags is not None else None,
                    json.dumps(embedding) if embedding is not None else None,
                    probable_person,
                    probable_score,
                    time.time(),
                    event_id,
                ),
            )

    def scenario_candidates(self, after_ts: float, limit: int = 20):
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            return [
                dict(row) for row in con.execute(
                    "SELECT * FROM scenarios WHERE end_ts>=? "
                    "ORDER BY end_ts DESC LIMIT ?",
                    (after_ts, limit),
                ).fetchall()
            ]

    def save_scenario(self, scenario: dict):
        with self._lock, self._connection() as con:
            con.execute(
                """
                INSERT INTO scenarios(
                    scenario_id, start_ts, end_ts, status, person, cameras,
                    event_count, updated_ts
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scenario_id) DO UPDATE SET
                    start_ts=excluded.start_ts, end_ts=excluded.end_ts,
                    status=excluded.status, person=excluded.person,
                    cameras=excluded.cameras, event_count=excluded.event_count,
                    updated_ts=excluded.updated_ts
                """,
                (
                    scenario["scenario_id"], scenario["start_ts"], scenario["end_ts"],
                    scenario["status"], scenario.get("person"), scenario["cameras"],
                    scenario["event_count"], time.time(),
                ),
            )

    def attach_scenario(self, event_id: str, scenario_id: str):
        with self._lock, self._connection() as con:
            con.execute(
                "UPDATE events SET scenario_id=?, updated_ts=? WHERE event_id=?",
                (scenario_id, time.time(), event_id),
            )

    def recent_scenarios(self, limit: int = 100):
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            return [
                dict(row) for row in con.execute(
                    "SELECT * FROM scenarios ORDER BY end_ts DESC LIMIT ?",
                    (max(1, min(limit, 500)),),
                ).fetchall()
            ]

    def queue_snapshot(self, event_id: str, camera: str, start_ts: float) -> bool:
        """Admit this snapshot without polling every kind of pending job.

        The ordered history writer may not yet have committed start_event.
        Make the parent and its pending job durable in the same transaction.
        A delayed retry remains delayed, including after a fresh MQTT update.
        """
        return self.queue_job(event_id, "snapshot", source=(camera, start_ts))

    def queue_job(self, event_id: str, kind: str, *, source=None):
        now = time.time()
        with self._lock, self._connection() as con:
            if source is not None:
                camera, start_ts = source
                if self.erased(event_id):
                    return False
                con.execute(
                    """INSERT INTO events(event_id, camera, start_ts, created_ts, updated_ts)
                       VALUES(?, ?, ?, ?, ?) ON CONFLICT(event_id) DO NOTHING""",
                    (event_id, camera, start_ts, now, now),
                )
                if not con.execute(
                    "SELECT 1 FROM events WHERE event_id=? AND camera=? AND status='processing'",
                    (event_id, camera),
                ).fetchone():
                    return False
            con.execute(
                """
                INSERT INTO jobs(event_id, kind, status, available_ts, updated_ts)
                VALUES(?, ?, 'pending', ?, ?)
                ON CONFLICT(event_id, kind) DO UPDATE SET
                    status='pending', available_ts=excluded.available_ts,
                    last_error=NULL, updated_ts=excluded.updated_ts
                WHERE jobs.status IN ('done', 'failed')
                """,
                (event_id, kind, now, now),
            )
            if source is not None:
                return bool(con.execute(
                    "SELECT 1 FROM jobs WHERE event_id=? AND kind=? AND status='pending' AND available_ts<=?",
                    (event_id, kind, now),
                ).fetchone())

    def mark_job_running(self, event_id: str, kind: str):
        with self._lock, self._connection() as con:
            con.execute(
                """
                UPDATE jobs SET status='running', attempts=attempts+1, updated_ts=?
                WHERE event_id=? AND kind=?
                """,
                (time.time(), event_id, kind),
            )

    def complete_job(self, event_id: str, kind: str):
        with self._lock, self._connection() as con:
            con.execute(
                "UPDATE jobs SET status='done', updated_ts=? WHERE event_id=? AND kind=?",
                (time.time(), event_id, kind),
            )

    def retry_job(
        self, event_id: str, kind: str, error: str, delay: float = 5.0,
        max_attempts: int = 5,
    ) -> str:
        now = time.time()
        with self._lock, self._connection() as con:
            row = con.execute(
                "SELECT attempts FROM jobs WHERE event_id=? AND kind=?",
                (event_id, kind),
            ).fetchone()
            attempts = int(row[0]) if row else 1
            status = "failed" if attempts >= max(1, int(max_attempts)) else "pending"
            con.execute(
                """
                UPDATE jobs SET status=?, available_ts=?, last_error=?, updated_ts=?
                WHERE event_id=? AND kind=?
                """,
                (
                    status, now + delay * max(1, attempts), error[:500], now,
                    event_id, kind,
                ),
            )
            return status

    def pending_jobs(self, limit: int = 100, *, kind: str | None = None):
        now = time.time()
        with self._lock, self._connection() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                """
                SELECT j.event_id, j.kind, e.camera, e.start_ts, e.end_ts
                FROM jobs j JOIN events e ON e.event_id=j.event_id
                WHERE j.status='pending' AND j.available_ts <= ?
                  AND e.status='processing'
                    AND (? IS NULL OR j.kind=?)
                ORDER BY j.updated_ts LIMIT ?
                """,
                (now, kind, kind, max(1, min(limit, 500))),
            ).fetchall()
            return [dict(row) for row in rows]

    def recover_running_jobs(self):
        with self._lock, self._connection() as con:
            con.execute(
                "UPDATE jobs SET status='pending', available_ts=?, updated_ts=? "
                "WHERE status='running'",
                (time.time(), time.time()),
            )
