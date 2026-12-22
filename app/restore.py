"""7.6.19: puts a backup back as one step: everything, or nothing.

The archive is unpacked and checked beside the live data first. Then whole folders and files change
places by renaming, with a journal: an error, a crash or a power cut leaves the state from before
(recover() at the next start). Merging only adds what is missing; the event history and the Access1
request journal belong to this installation and are never merged."""
import json
import logging
import os
import shutil
import sqlite3
import tarfile
import threading
import time
import zlib
from contextlib import closing, nullcontext
from pathlib import Path, PurePosixPath

from . import setup_wizard
from .backup_util import BACKUP_FILES, FORMAT, write_backup_file
from .camera_profiles import restored_profiles
from .gallery import Gallery, _same_name

log = logging.getLogger("faceid.restore")
WORK, JOURNAL = "restore-work", "restore-journal.json"
FOLDERS = ("persons", "ignored", "body", "guests")
PROFILES = "camera_profiles.json"
# Databases are put in place at the next start, before anything opens them.
PENDING = {"audit.db": "audit.restore-pending", "access1-requests.db": "access1-requests.restore-pending"}
# 7.6.20: what FaceID reads from them. A backup's database without these is not one of FaceID's.
COLUMNS = {
    "audit.db": {"events": {"event_id", "camera", "start_ts", "end_ts", "status", "person", "score", "margin",
                            "confirmations", "created_ts", "updated_ts"},
                 "observations": {"id", "event_id", "attempt", "ts", "status"}},
    "access1-requests.db": {"access1_attempts": {"request_id", "face_event_id", "ts", "state", "payload", "result",
                                                 "camera", "slug"}},
}
_running = threading.Lock()
_waiting = set()        # data folders whose restore needs a restart before a door may be asked for


class Busy(RuntimeError):
    pass


def waiting(data_dir: Path) -> bool:
    """7.6.20: people and history are not from the same time until FaceID restarts; no door requests.
    Memory only: asked on the way to every request."""
    return data_dir in _waiting


def _unsettled(data_dir: Path) -> bool:
    return any((data_dir / name).exists() for name in (JOURNAL, *PENDING.values()))


def _unpack(source, target: Path) -> None:
    """Every file FaceID knows, under its live name. ValueError when this is no usable backup."""
    try:
        with tarfile.open(fileobj=source, mode="r:gz") as tar:
            members = tar.getmembers()
            # Tar can stop at its first zero block. Read through the gzip
            # trailer as well, so a damaged backup fails before any restore.
            while tar.fileobj.read(1 << 20):
                pass
            for member in members:
                path = PurePosixPath(member.name)
                if (".." in path.parts or "\\" in member.name or ":" in member.name
                        or path.parts and path.parts[0] not in (*FOLDERS, "system", "manifest.json")):
                    raise ValueError(f"הגיבוי מכיל נתיב לא מורשה: {member.name}")
                if path.name == "classifier.pkl":
                    raise ValueError("הגיבוי מכיל מודל גוף בר הרצה, שאינו מתקבל מגיבוי")
            for member in members:
                path = PurePosixPath(member.name)
                if not path.parts:
                    continue
                if path.parts[0] in FOLDERS:
                    live = target.joinpath(*path.parts)
                    (target / path.parts[0]).mkdir(exist_ok=True)
                elif path.parts[0] == "system" and len(path.parts) == 2 and path.name in (*BACKUP_FILES, *PENDING):
                    live = target / PENDING.get(path.name, path.name)
                elif path.parts == ("manifest.json",):
                    live = target / path.name
                else:
                    continue
                if member.isfile():
                    live.parent.mkdir(parents=True, exist_ok=True)
                    with tar.extractfile(member) as data, live.open("wb") as handle:
                        shutil.copyfileobj(data, handle, 1 << 20)
    except (tarfile.TarError, EOFError, zlib.error) as exc:
        raise ValueError("קובץ הגיבוי פגום או אינו גיבוי של FaceID") from exc
    except OSError as exc:
        if exc.errno is None:       # gzip reports a damaged archive this way
            raise ValueError("קובץ הגיבוי פגום או אינו גיבוי של FaceID") from exc
        raise


def _check(new: Path, merge: bool) -> list:
    """ValueError when the backup cannot be used. Returns the people left out because they are damaged."""
    for name in ("manifest.json", *BACKUP_FILES):
        try:
            value = json.loads((new / name).read_text(encoding="utf-8")) if (new / name).is_file() else {}
        except ValueError:
            raise ValueError(f"קובץ פגום בגיבוי: {name}") from None
        if name in ("manifest.json", PROFILES) and not isinstance(value, dict):
            raise ValueError(f"קובץ פגום בגיבוי: {name}")
        if name == "manifest.json" and isinstance(value.get("format"), int) and value["format"] > FORMAT:
            raise ValueError("הגיבוי נוצר בגרסת FaceID חדשה יותר")
    if not (new / "persons").is_dir() and not merge:
        raise ValueError("בקובץ הגיבוי אין גלריית אנשים")
    for database, name in PENDING.items():
        if (new / name).is_file():
            try:
                with closing(sqlite3.connect(f"file:{(new / name).resolve().as_posix()}?mode=ro", uri=True)) as con:
                    sound = con.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok" and all(
                        columns <= {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
                        for table, columns in COLUMNS[database].items())
            except sqlite3.DatabaseError:
                sound = False
            if not sound:
                raise ValueError("בסיס הנתונים שבגיבוי פגום")
    damaged = Gallery(new).damaged
    for slug in damaged:
        shutil.rmtree(new / "persons" / slug)
    return damaged


def _missing(new: Path, data_dir: Path, people, broken) -> tuple:
    """For a merge: the paths that are not here yet or cannot be read here, and the people who already are."""
    paths, kept = [], []
    for person in sorted((new / "persons").iterdir()):
        name = json.loads((person / "meta.json").read_text(encoding="utf-8")).get("name", person.name) \
            if (person / "meta.json").is_file() else None
        if name is None:
            continue
        here = (data_dir / "persons" / person.name).exists() and f"persons/{person.name}" not in broken
        if here or any(_same_name(name, known) for known in people):
            kept.append(name)
        else:
            paths.append(f"persons/{person.name}")
    for folder in FOLDERS[1:]:
        paths += [path.relative_to(new).as_posix() for path in sorted((new / folder).rglob("*")) if path.is_file()]
    paths += [name for name in BACKUP_FILES if (new / name).is_file()]
    return [path for path in paths if path in broken or not (data_dir / path).exists()], kept


def _remove(path: Path) -> None:
    shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)


def _undo(data_dir: Path, gallery, reload: bool = True) -> None:
    """7.6.21: the files go back, then the people in memory. When either fails, memory and disk may
    differ: no door request, no change to a person and no other restore until FaceID restarts. Only
    files that could not go back may be tried again."""
    _waiting.add(data_dir.resolve())
    gallery.outdated = True
    recover(data_dir)
    if reload:
        gallery.reload()
    gallery.outdated = False


def _swap(data_dir: Path, paths: list, gallery) -> None:
    """Put new/<path> in the place of each live path, all of them or none. Reading the people is the
    last step that can still refuse."""
    work, journal = data_dir / WORK, data_dir / JOURNAL
    present = {path: (data_dir / path).exists() for path in paths}
    read = False
    try:
        setup_wizard._write_json(journal, {"paths": present})
        for path, existed in present.items():
            live, before = data_dir / path, work / "old" / path
            if existed:
                before.parent.mkdir(parents=True, exist_ok=True)
                live.replace(before)
            live.parent.mkdir(parents=True, exist_ok=True)
            (work / "new" / path).replace(live)
        gallery.reload()
        read = True
        journal.unlink()        # from here on the restore counts
    except BaseException:
        _undo(data_dir, gallery, reload=read)
        raise


def recover(data_dir: Path) -> bool:
    """Undo a restore that did not finish. Also removes what a finished one left behind."""
    work, journal = data_dir / WORK, data_dir / JOURNAL
    unfinished = journal.exists()
    if unfinished:
        for path, existed in json.loads(journal.read_text(encoding="utf-8"))["paths"].items():
            live, before = data_dir / path, work / "old" / path
            if not existed:
                _remove(live)
            elif before.exists():
                _remove(live)
                before.replace(live)
        journal.unlink()
        log.warning("an interrupted restore was undone; everything is as before it")
    journal.with_name(journal.name + ".tmp").unlink(missing_ok=True)
    shutil.rmtree(work, ignore_errors=True)
    return unfinished


def restore(source, *, data_dir: Path, gallery, profiles=None, merge: bool = False) -> dict:
    """ValueError: the file cannot be used. Busy: another restore runs. After any error the data is as before."""
    if not _running.acquire(blocking=False):
        raise Busy("שחזור אחר עדיין פועל")
    try:
        if (data_dir / JOURNAL).exists():
            _undo(data_dir, gallery)
        if gallery.outdated or _unsettled(data_dir):
            raise Busy("השחזור הקודם ממתין להפעלה מחדש של FaceID. הפעילו מחדש ואז שחזרו")
        recover(data_dir)       # what an earlier one left behind
        new = data_dir / WORK / "new"
        new.mkdir(parents=True)
        _unpack(source, new)
        damaged = _check(new, merge)
        for folder in FOLDERS:
            (new / folder).mkdir(exist_ok=True)
        getattr(os, "sync", lambda: None)()         # the files before their names
        safety = None if merge else write_backup_file(data_dir, data_dir / "backups" / "before-restore")
        with setup_wizard._files_lock, getattr(profiles, "_lock", None) or nullcontext(), gallery.assignment_lock:
            kept, broken = [], set()
            if merge:
                broken = {f"persons/{slug}" for slug in gallery.damaged}
                if profiles is not None and profiles.unreadable():
                    broken.add(PROFILES)
                paths, kept = _missing(new, data_dir, [entry["name"] for entry in gallery._cache.values()], broken)
            else:
                paths = [*FOLDERS, *(name for name in (*BACKUP_FILES, *PENDING.values()) if (new / name).is_file())]
            if PROFILES in paths and profiles is not None:
                # 7.6.17: a backup brings no door permission back; each is switched on by hand.
                earlier = json.loads((new / PROFILES).read_text(encoding="utf-8"))
                setup_wizard._write_json(new / PROFILES, restored_profiles(earlier, profiles._read()))
            count = sum(1 for path in paths for file in ([new / path] if (new / path).is_file() else (new / path).rglob("*"))
                        if file.is_file())
            if not merge:
                _waiting.add(data_dir.resolve())
            _swap(data_dir, paths, gallery)
            for path in broken.intersection(paths):     # what could not be read is kept for a look
                aside = data_dir / "backups" / "damaged" / f"{time.time_ns() // 1_000_000}-{Path(path).name}"
                try:
                    aside.parent.mkdir(parents=True, exist_ok=True)
                    (data_dir / WORK / "old" / path).replace(aside)
                except OSError:
                    log.exception("A damaged part that was replaced could not be kept: %s", path)
        shutil.rmtree(data_dir / WORK, ignore_errors=True)
        return {"restored_files": count, "mode": "merge" if merge else "replace", "persons": len(gallery.persons()),
                # people and ignored faces count at once; everything else is read at the next start
                "restart_required": any(path.split("/")[0] not in ("persons", "ignored") for path in paths),
                "safety_backup": str(safety) if safety else None, "kept": kept, "damaged": damaged}
    finally:
        if not (data_dir / JOURNAL).exists():
            shutil.rmtree(data_dir / WORK, ignore_errors=True)
        (_waiting.add if gallery.outdated or _unsettled(data_dir) else _waiting.discard)(data_dir.resolve())
        _running.release()
