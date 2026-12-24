"""Backup der Galerie (persons + ignored) als tar.gz — geteilt von API und Auto-Scheduler."""
import io
import itertools
import logging
import tarfile
import threading
import time
import json
import os
import sqlite3
import tempfile
import uuid
from pathlib import Path

log = logging.getLogger("faceid.backup")

# Nur die unersetzliche Handarbeit sichern — nicht die Unknown-Queue oder Frigate-Vollbilder.
BACKUP_SUBDIRS = ("persons", "ignored", "body", "guests")
FORMAT = 6
BACKUP_FILES = (
    "settings.json", "learning_runs.json", "frigate_sync.json",
    "camera_profiles.json", "access_control.json", "guest_access.json",
    "site_map.json", "schema.json", "access1.json",
)


def _safe_backup_member(info: tarfile.TarInfo):
    # sklearn's pickle is executable on load. Preserve reviewed material and status,
    # then retrain after restore instead of accepting an executable model in uploads.
    if info.name.endswith("/classifier.pkl"):
        return None
    return info


def _add_audit_snapshot(tar: tarfile.TarFile, audit: Path, arcname: str = "system/audit.db"):
    """Use SQLite's online backup API so WAL-resident events are included.
    7.6.12: also for the Access1 request journal, under its own name."""
    descriptor, temporary = tempfile.mkstemp(prefix="faceid-audit-", suffix=".db")
    os.close(descriptor)
    try:
        source = sqlite3.connect(f"file:{audit.resolve()}?mode=ro", uri=True, timeout=15)
        destination = sqlite3.connect(temporary)
        try:
            source.backup(destination)
        finally:
            destination.close(); source.close()
        tar.add(temporary, arcname=arcname)
    finally:
        Path(temporary).unlink(missing_ok=True)


def build_backup_gz(data_dir: Path) -> bytes:
    """Aktuelle Galerie als gzip-tar-Bytes."""
    buf = io.BytesIO()
    _build_backup(data_dir, buf)
    return buf.getvalue()


def _build_backup(data_dir: Path, output):
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        for sub in BACKUP_SUBDIRS:
            d = data_dir / sub
            if d.exists():
                tar.add(d, arcname=sub, filter=_safe_backup_member)
        for name in BACKUP_FILES:
            path = data_dir / name
            if path.is_file():
                tar.add(path, arcname=f"system/{name}")
        audit = data_dir / "audit.db"
        if audit.is_file():
            _add_audit_snapshot(tar, audit)
        journal = data_dir / "access1-requests.db"
        if journal.is_file():
            _add_audit_snapshot(tar, journal, "system/access1-requests.db")
        manifest = json.dumps({
            "format": FORMAT, "created": time.time(),
            "includes": [*BACKUP_SUBDIRS, "settings", "learning-runs", "sync-ledger", "camera-profiles", "access-policy", "guest-access", "site-map", "schema", "audit-history", "access1-requests"],
            "excludes": ["frigate-credentials", "mqtt-credentials", "clips", "media-cache"],
            "restore_note": "body classifier is rebuilt from reviewed material after restore",
        }, indent=2).encode("utf-8")
        info = tarfile.TarInfo("manifest.json")
        info.size = len(manifest); info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(manifest))


def write_backup_file(data_dir: Path, backup_dir: Path) -> Path:
    backup_dir = validate_backup_dir(data_dir, backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    temporary = backup_dir / f".faceid-backup-{ts}.{uuid.uuid4().hex}.tmp"
    claimed = None
    try:
        with temporary.open("xb") as handle:
            _build_backup(data_dir, handle)     # 7.6.19: straight to the disk, not through memory
            handle.flush()
            os.fsync(handle.fileno())
        # 7.6.19: the name is claimed first, so two backups of one second are two files.
        for number in itertools.count(1):
            path = backup_dir / f"faceid-backup-{ts}{f'-{number}' if number > 1 else ''}.tar.gz"
            try:
                path.open("xb").close()
                break
            except FileExistsError:
                continue
        claimed = path
        os.replace(temporary, path)
        claimed = None
    finally:
        temporary.unlink(missing_ok=True)
        if claimed is not None:
            claimed.unlink(missing_ok=True)
    return path


def validate_backup_dir(data_dir: Path, backup_dir: Path) -> Path:
    target = backup_dir.expanduser().resolve()
    if os.environ.get("FACEID_ADDON") == "1":
        if not any(target == root or root in target.parents
                   for root in (Path('/data').resolve(), Path('/share').resolve())):
            raise ValueError('Backup directory must be inside /data or /share')
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=target):
        pass
    return target


def prune_backups(backup_dir: Path, keep: int):
    if keep <= 0:
        return
    files = sorted(backup_dir.glob("faceid-backup-*.tar.gz"), reverse=True,
                   key=lambda path: (path.name[:29], len(path.name), path.name))     # by second, then "-2", "-3"
    for old in files[keep:]:
        old.unlink(missing_ok=True)


def start_auto_backup(cfg_faceid: dict, data_dir: Path, clean=None):
    """Täglicher Backup-Thread, wenn faceid.backup_enabled gesetzt ist.
    Liest die Config bei jedem Tick neu (Settings-Tab wirkt live).
    7.10.1: `clean` removes expired history once a day at the same hour, before the backup;
    the start of FaceID has already done it for today."""
    def loop():
        last_day = None
        cleaned = time.strftime("%Y-%m-%d")
        while True:
            try:
                now = time.localtime()
                day = time.strftime("%Y-%m-%d", now)
                if clean is not None and day != cleaned and now.tm_hour >= int(cfg_faceid.get("backup_hour", 3)):
                    cleaned = day
                    clean()
            except Exception:
                log.exception("daily history clean-up failed")
            try:
                if cfg_faceid.get("backup_enabled"):
                    hour = int(cfg_faceid.get("backup_hour", 3))
                    now = time.localtime()
                    day = time.strftime("%Y-%m-%d", now)
                    if now.tm_hour >= hour and day != last_day:
                        backup_dir = Path(cfg_faceid.get("backup_dir") or (data_dir / "backups"))
                        p = write_backup_file(data_dir, backup_dir)
                        prune_backups(backup_dir, int(cfg_faceid.get("backup_keep", 7)))
                        last_day = day
                        log.info("auto backup written: %s", p)
            except Exception:
                log.exception("auto backup failed")
            time.sleep(300)  # alle 5 Min prüfen

    threading.Thread(target=loop, daemon=True, name="faceid-autobackup").start()
