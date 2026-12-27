"""7.6.11: Access1 requests in their own small database, apart from the history.

Before every POST the request is reserved here once, under its deterministic request ID, so the
same request is never sent twice. Until 7.6.10 this row lived in the history database, whose
locks then stopped door requests (17 Dec 2026). Here only the Access1 connector writes, one
operation at a time, and every wait is bounded by the request's own deadline.

The rows of 7.6.10 (table ``access1_attempts`` in audit.db) are copied and left in place, so a
rollback to 7.6.10 still sees its own history. 7.6.12: rows that 7.6.10 wrote after such a
rollback are copied on the next start too. Access1 itself refuses a second request with the same
ID (faceid.reserve), so neither direction can send one request twice.

7.6.12: door claims (who already asked at which door camera) are kept here until valid video shows
the person gone. A restart, lost video or elapsed time never proves a departure.

7.6.13: a claim belongs to its request; no other request replaces it or ends it. Requests written
by an older version (which kept no claims) give theirs back at the next start, once.
"""
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

log = logging.getLogger("faceid.access1")

FILE_NAME = "access1-requests.db"
DAMAGED_NAME = "access1-requests.damaged"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS access1_attempts (
    request_id TEXT PRIMARY KEY, face_event_id TEXT NOT NULL, ts REAL NOT NULL,
    state TEXT NOT NULL, payload TEXT, result TEXT, camera TEXT, slug TEXT);
CREATE INDEX IF NOT EXISTS access1_attempts_ts ON access1_attempts(ts);
CREATE INDEX IF NOT EXISTS access1_attempts_event ON access1_attempts(face_event_id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS door_claims (
    camera TEXT NOT NULL, slug TEXT NOT NULL, ts REAL NOT NULL, request_id TEXT,
    PRIMARY KEY (camera, slug));
"""


def _locked(exc):
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _meta(con, key):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _set_meta(con, key, value):
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(value)))


class RequestJournal:
    def __init__(self, path, *, expected=False):
        """`expected`: this installation had a journal before. When it is gone or damaged, who
        stands at a door is unknown (`recovering`)."""
        self.path = Path(path)
        self._lock = threading.Lock()
        self._con = None
        self.ready = False
        self._releases = {}      # (camera, person) -> departure not written yet
        self._last = 0.0         # newest claim or departure, see `_next`
        self._release_cond = threading.Condition()
        self._release_thread = None
        lost = expected and not self.path.is_file()
        try:
            self._open()
        except sqlite3.OperationalError:
            raise           # busy or unreadable now; not proof of damage
        except sqlite3.DatabaseError:
            log.error("Access1 request journal is damaged; it is set aside and a new one is started")
            for end in ("", "-wal", "-shm"):
                source = self.path.with_name(self.path.name + end)
                if source.exists():
                    os.replace(source, self.path.with_name(DAMAGED_NAME + end))
            lost = True
            self._open()
        if lost:
            self._con.execute("INSERT OR IGNORE INTO meta VALUES('recovering','[]')")
            log.warning("Access1 request journal was lost; who is at a door now asks again after leaving")

    def _open(self):
        con = sqlite3.connect(str(self.path), timeout=2, isolation_level=None, check_same_thread=False)
        try:
            # Set once; WAL readers never wait for the writer.
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.executescript(_SCHEMA)
            # A request still pending at start-up has an unknown outcome. Never send it again.
            con.execute("UPDATE access1_attempts SET state='unconfirmed' WHERE state='pending'")
        except Exception:
            con.close()
            raise
        self._con = con

    def _next(self):
        """The time of a new claim or departure, later than every one before it: a clock that is set
        back must not leave a claim that no departure can end. The caller holds `_release_cond`."""
        self._last = max(time.time(), self._last + 1e-6)
        return self._last

    @contextmanager
    def _session(self, seconds):
        """The journal connection for one operation, or None when it was not free in time.

        7.6.12: one deadline for both waits, the journal lock and the database; until 7.6.11 each
        could take the whole time. An open transaction is always rolled back and the lock always
        released, whatever fails."""
        deadline = time.monotonic() + max(0.0, float(seconds))
        if not self._lock.acquire(timeout=max(0.0, float(seconds))):
            yield None
            return
        try:
            left = deadline - time.monotonic()
            if left <= 0:
                yield None
            else:
                self._con.execute(f"PRAGMA busy_timeout={max(1, int(left * 1000))}")
                yield self._con
        finally:
            try:
                if self._con.in_transaction:
                    self._con.execute("ROLLBACK")
            except sqlite3.Error:
                log.warning("Access1 request journal: rollback failed", exc_info=True)
            finally:
                self._lock.release()

    def migrate(self, audit_path, *, seconds=10.0, resolve=None):
        """Copy the rows 7.6.10 wrote in audit.db that are not here yet. Idempotent. Returns the
        number of rows read. Raises when the journal or the old database cannot be read.

        7.6.13: the latest request of each person at each camera that an older version wrote gives
        its door claim back, whatever its age; valid video ends it within seconds when the person
        is gone. `resolve(payload)` names the (camera, person) of a 7.6.10 request. Claims this
        version or 7.6.12 kept are never made again."""
        rows = []
        legacy = Path(audit_path) if audit_path else None
        with self._session(seconds) as con:
            if con is None:
                raise RuntimeError("request journal busy")
            migrated = _meta(con, "migrated")
            mark = _meta(con, "legacy_ts")
            if mark is None:
                # 7.6.11 copied everything once and stopped looking; what 7.6.10 wrote after a
                # rollback is newer than that copy.
                mark = float(migrated.get("ts", 0.0)) if isinstance(migrated, dict) else 0.0
            if legacy is not None and legacy.is_file():
                uri = legacy.resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True, timeout=max(0.05, seconds))) as old:
                    old.row_factory = sqlite3.Row
                    if old.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                   "AND name='access1_attempts'").fetchone():
                        rows = [dict(row) for row in old.execute(
                            "SELECT * FROM access1_attempts WHERE ts>?", (mark,))]
            con.execute("BEGIN IMMEDIATE")
            # Rows up to here were reserved by a version that keeps claims itself.
            kept = _meta(con, "reserved_ts")
            if kept is None:
                kept = (con.execute("SELECT MAX(ts) FROM access1_attempts").fetchone()[0] or 0.0
                        if _meta(con, "claims_kept") is not None else 0.0)
            copied = []
            for row in rows:
                camera = slug = None
                if "payload" in row:
                    values = (row["request_id"], row["face_event_id"], row["ts"],
                              "unconfirmed" if row["state"] == "pending" else row["state"],
                              row["payload"], row["result"])
                    if resolve is not None:
                        try:
                            camera, slug = resolve(json.loads(row["payload"])) or (None, None)
                        except (TypeError, ValueError, AttributeError):
                            pass
                else:   # the schema before 7.x: keep the old row as its result
                    values = (row["request_id"], row["face_event_id"], row["ts"], "historical",
                              None, json.dumps(row))
                if con.execute("INSERT OR IGNORE INTO access1_attempts VALUES(?,?,?,?,?,?,?,?)",
                               (*values, camera, slug)).rowcount:
                    copied.append((row["request_id"],))
            mark = max([mark] + [float(row["ts"]) for row in rows])
            con.execute("CREATE TEMP TABLE IF NOT EXISTS copied (request_id TEXT PRIMARY KEY)")
            con.execute("DELETE FROM copied")
            con.executemany("INSERT INTO copied VALUES(?)", copied)
            con.execute("INSERT OR IGNORE INTO door_claims(camera,slug,ts,request_id) "
                        "SELECT camera,slug,MAX(ts),request_id FROM access1_attempts "
                        "WHERE (ts>? OR request_id IN (SELECT request_id FROM copied)) "
                        "AND state NOT IN ('blocked','historical') AND camera IS NOT NULL AND slug IS NOT NULL "
                        "GROUP BY camera,slug", (kept,))
            newest = con.execute("SELECT MAX(ts) FROM access1_attempts").fetchone()[0] or 0.0
            _set_meta(con, "reserved_ts", max(float(kept), float(newest)))
            if _meta(con, "claims_kept") is None:
                _set_meta(con, "claims_kept", time.time())
            if migrated is None:
                con.execute("INSERT INTO meta VALUES('migrated',?)",
                            (json.dumps({"rows": len(rows), "ts": time.time()}),))
            con.execute("INSERT OR REPLACE INTO meta VALUES('legacy_ts',?)", (json.dumps(mark),))
            newest = con.execute("SELECT MAX(ts) FROM door_claims").fetchone()[0] or 0.0
            con.execute("COMMIT")
        with self._release_cond:
            self._last = max(self._last, newest)
        self.ready = True
        return len(rows)

    def reserve(self, request_id, face_event_id, payload, *, camera, slug, seconds, claim=True, visit=None):
        """'reserved', 'duplicate', 'held' or 'busy'. Waits at most `seconds` in all.

        7.6.12: the person's door claim at this camera is stored with the request.
        7.6.13: 'held' when another request of this visit has the claim. A departure still waiting
        to be written counts first, so somebody who left and came back is not refused. `claim` is
        False for cameras where nothing tells FaceID that a person left (Frigate's wake-up)."""
        with self._session(seconds) as con:
            if con is None:
                return "busy"
            try:
                con.execute("BEGIN IMMEDIATE")
                now = time.time()
                claim = bool(claim and camera and slug)
                if visit is not None:
                    if not claim or not isinstance(visit, str) or not visit.strip() or len(visit) > 256:
                        con.execute("ROLLBACK")
                        return "held"
                    # Keep the active visit across claim releases and the recent
                    # ones while an interleaved submission could still be fresh.
                    key = "entry8_visits:" + json.dumps([camera, slug])
                    recent = _meta(con, key) or {}
                    previous = recent.get(visit)
                    if previous:
                        row = con.execute("SELECT state FROM access1_attempts WHERE request_id=?",
                                          (previous[0],)).fetchone()
                        if not row or row[0] != "blocked":
                            con.execute("ROLLBACK")
                            return "held"
                    recent = {v: item for v, item in recent.items() if now - item[1] < 10}
                    recent[visit] = [request_id, now]
                    _set_meta(con, key, recent)
                con.execute("INSERT INTO access1_attempts VALUES(?,?,?,?,?,?,?,?)",
                            (request_id, face_event_id, now, "pending", json.dumps(payload), None,
                             camera, slug))
                if claim:
                    with self._release_cond:
                        left, since = self._releases.get((camera, slug)), self._next()
                    if left is not None:
                        con.execute("DELETE FROM door_claims WHERE camera=? AND slug=? AND ts<=?",
                                    (camera, slug, left))
                    if not con.execute("INSERT OR IGNORE INTO door_claims VALUES(?,?,?,?)",
                                       (camera, slug, since, request_id)).rowcount:
                        con.execute("ROLLBACK")
                        return "held"
                _set_meta(con, "reserved_ts", now)
                con.execute("COMMIT")
                return "reserved"
            except sqlite3.IntegrityError:
                return "duplicate"
            except sqlite3.OperationalError as exc:
                if _locked(exc):
                    return "busy"
                raise

    def update(self, request_id, state, result, *, seconds=5.0):
        """Record a request's outcome. False when the journal could not take it in time.

        A request that never left (``blocked``) holds no door claim."""
        with self._session(seconds) as con:
            if con is None:
                log.warning("Access1 request journal busy; outcome of %s not recorded", request_id)
                return False
            try:
                con.execute("BEGIN IMMEDIATE")
                con.execute("UPDATE access1_attempts SET state=?,result=? WHERE request_id=?",
                            (state, json.dumps(result), request_id))
                if state == "blocked":
                    con.execute("DELETE FROM door_claims WHERE request_id=?", (request_id,))
                con.execute("COMMIT")
                return True
            except sqlite3.OperationalError as exc:
                if not _locked(exc):
                    raise
                log.warning("Access1 request journal busy; outcome of %s not recorded", request_id)
                return False

    def reserve_receipt(self, request_id, camera, slug, *, visit=None, each_grant=False):
        """Consume once before reporting. Optional per-grant delivery has no time-based cooldown."""
        with self._session(0.15) as con:
            if con is None:
                return False
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT ts FROM access1_attempts WHERE request_id=? AND camera=? "
                              "AND slug=? AND state='relay_activated'", (request_id, camera, slug)).fetchone()
            now = time.time()
            if not row or not 0 <= now - row[0] < 10:
                return False
            key = 'ha_receipt:' + camera
            last = _meta(con, key) or {}
            # Only a fresh Access1 transaction can be reported. Keep every consumed
            # ID for its entire eligibility period, including interleaved grants.
            sent = {rid: ts for rid, ts in last.get('sent', {}).items() if now - ts < 10}
            if request_id in sent:
                return False
            if not each_grant and (now - last.get('at', 0) < 8 or now - last.get('people', {}).get(slug, 0) < 30):
                return False
            sent[request_id] = row[0]
            people = {name: at for name, at in last.get('people', {}).items() if now - at < 30}
            people[slug] = now
            # A renewed door claim need not mean a new visit. Consume at most once
            # per continuous visit even after the time windows expire or HA times out.
            if visit is not None and not each_grant:
                if not isinstance(visit, str) or not visit or len(visit) > 256:
                    return False
                visit_key = 'ha_last_visit:' + json.dumps([camera, slug])
                if _meta(con, visit_key) == visit:
                    return False
                _set_meta(con, visit_key, visit)
            _set_meta(con, key, {'at': now, 'people': people, 'sent': sent})
            con.execute("COMMIT")
            return True

    def state(self, request_id, *, seconds=2.0):
        with self._session(seconds) as con:
            if con is None:
                return None
            row = con.execute("SELECT state FROM access1_attempts WHERE request_id=?",
                              (request_id,)).fetchone()
            return row[0] if row else None

    def recent(self, limit=100, *, seconds=2.0):
        with self._session(seconds) as con:
            if con is None:
                return []
            cursor = con.execute("SELECT request_id,face_event_id,ts,state,result FROM access1_attempts "
                                 "ORDER BY ts DESC LIMIT ?", (int(limit),))
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]

    def visit_attempts(self, events):
        """Read a visit independently of the writer lock and the recent-100 window."""
        attempts = []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)) as con:
            con.row_factory = sqlite3.Row
            con.execute("BEGIN")
            for start in range(0, len(events), 400):
                batch = events[start:start+400]
                marks = ','.join('?' for _ in batch)
                rows = con.execute("SELECT request_id,face_event_id,ts,state,result FROM access1_attempts "
                                   f"WHERE face_event_id IN ({marks})", batch)
                attempts.extend(dict(row) for row in rows)
        return sorted(attempts, key=lambda row: row['ts'], reverse=True)

    def claims(self, *, seconds=10.0):
        """(camera, person) of every door claim no verified departure has ended. Raises when the
        journal cannot answer: requests wait until it can."""
        with self._session(seconds) as con:
            if con is None:
                raise RuntimeError("request journal busy")
            return [(camera, slug) for camera, slug in
                    con.execute("SELECT camera,slug FROM door_claims ORDER BY ts")]

    def release_later(self, camera, slug, ts=None):
        """Valid video showed the person gone: their claim ends. Written off the caller's thread;
        when the journal is busy it is retried, and a lost one only keeps a claim longer."""
        if not (isinstance(camera, str) and isinstance(slug, str)):
            return
        with self._release_cond:
            # One entry per camera and person, so none is ever pushed out by others.
            self._releases[camera, slug] = self._next() if ts is None else ts
            if self._release_thread is None:
                self._release_thread = threading.Thread(target=self._write_releases, daemon=True,
                                                        name="access1-claims")
                self._release_thread.start()
            self._release_cond.notify()

    def _write_releases(self):
        while True:
            with self._release_cond:
                while not self._releases:
                    self._release_cond.wait()
                (camera, slug), ts = next(iter(self._releases.items()))
            try:
                done = self.release(camera, slug, ts)
            except Exception:
                log.warning("Access1 request journal: a door claim could not be released; retried", exc_info=True)
                done = False
            with self._release_cond:
                if self._releases.get((camera, slug)) == ts:
                    del self._releases[camera, slug]
                    if not done:
                        self._releases[camera, slug] = ts       # after the others
            if not done:
                time.sleep(2.0)

    def release(self, camera, slug, ts, *, seconds=5.0):
        """End claims of this person here that are not newer than the departure. False when busy."""
        with self._session(seconds) as con:
            if con is None:
                return False
            try:
                con.execute("DELETE FROM door_claims WHERE camera=? AND slug=? AND ts<=?", (camera, slug, ts))
                return True
            except sqlite3.OperationalError as exc:
                if _locked(exc):
                    return False
                raise

    def pending_releases(self):
        with self._release_cond:
            return len(self._releases)

    def recovering(self, *, seconds=10.0):
        """None normally. After a lost journal: the cameras whose first look is already over."""
        with self._session(seconds) as con:
            if con is None:
                raise RuntimeError("request journal busy")
            return _meta(con, "recovering")

    def recovered(self, camera, *, seconds=5.0):
        with self._session(seconds) as con:
            if con is None:
                return False
            done = _meta(con, "recovering")
            if done is not None and camera not in done:
                _set_meta(con, "recovering", sorted([*done, camera]))
            return True

    def prune(self, cutoff):
        with self._session(5.0) as con:
            if con is None:
                return
            con.execute("DELETE FROM access1_attempts WHERE ts < ?", (cutoff,))
            con.execute("DELETE FROM door_claims WHERE ts < ?", (cutoff,))

    def delete_events(self, event_ids, *, seconds=10.0):
        """A person's history is deleted: their requests go with it. Raises when busy."""
        if not event_ids:
            return
        with self._session(seconds) as con:
            if con is None:
                raise RuntimeError("request journal busy")
            con.execute("BEGIN IMMEDIATE")
            ids = [(event_id,) for event_id in event_ids]
            con.executemany("DELETE FROM door_claims WHERE request_id IN "
                            "(SELECT request_id FROM access1_attempts WHERE face_event_id=?)", ids)
            con.executemany("DELETE FROM access1_attempts WHERE face_event_id=?", ids)
            con.execute("COMMIT")


def merge_restored(restored, current):
    """A backup's journal is put in place before start-up, with everything recorded since.

    7.6.13: the working journal wins for every request it knows: its result is newer, and a claim
    it no longer holds has ended. Only a result it never received is taken from the backup."""
    restored, current = Path(restored), Path(current)
    with closing(sqlite3.connect(str(restored), isolation_level=None)) as con:
        con.executescript(_SCHEMA)
        con.execute("UPDATE access1_attempts SET state='unconfirmed' WHERE state='pending'")
        if not current.is_file():
            return
        con.execute("ATTACH DATABASE ? AS live", (str(current),))
        tables = {row[0] for row in con.execute("SELECT name FROM live.sqlite_master WHERE type='table'")}
        con.execute("BEGIN IMMEDIATE")
        if "access1_attempts" in tables:
            if "door_claims" in tables:
                con.execute("DELETE FROM main.door_claims WHERE request_id IN "
                            "(SELECT request_id FROM live.access1_attempts)")
            columns = [row[1] for row in con.execute("PRAGMA live.table_info(access1_attempts)")]
            names = ",".join(name for name in ("request_id", "face_event_id", "ts", "state", "payload",
                                                 "result", "camera", "slug") if name in columns)
            con.execute(f"INSERT OR REPLACE INTO main.access1_attempts({names}) "
                        f"SELECT {names} FROM live.access1_attempts l WHERE NOT (l.state IN ('pending','unconfirmed') "
                        "AND EXISTS (SELECT 1 FROM main.access1_attempts m WHERE m.request_id=l.request_id))")
            con.execute("UPDATE main.access1_attempts SET state='unconfirmed' WHERE state='pending'")
        if "door_claims" in tables:
            con.execute("INSERT OR REPLACE INTO main.door_claims SELECT * FROM live.door_claims")
        if "meta" in tables:
            for key in ("legacy_ts", "reserved_ts"):
                theirs = con.execute("SELECT value FROM live.meta WHERE key=?", (key,)).fetchone()
                if theirs:
                    _set_meta(con, key, max(float(json.loads(theirs[0])), float(_meta(con, key) or 0.0)))
            con.execute("INSERT OR IGNORE INTO main.meta SELECT key,value FROM live.meta "
                        "WHERE key IN ('claims_kept','migrated','recovering')")
        con.execute("COMMIT")
        con.execute("DETACH DATABASE live")
