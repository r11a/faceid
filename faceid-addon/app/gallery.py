"""Personen-Galerie: pro Person ein Ordner mit Gesichts-Crops + Embedding-Matrix.

Matching per Cosine-Similarity (Embeddings sind L2-normiert -> Dot-Product).
Kein Training, kein Overfitting: jedes Bild ist ein eigener Vergleichspunkt.
"""
import json
import functools
import hashlib
import logging
import unicodedata
import os
import re
import shutil
import threading
import time
import uuid
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
from . import FACE_VECTOR_SIZE

log = logging.getLogger(__name__)


def _atomic_write_bytes(path: Path, data: bytes):
    """Write a file in-place atomically so a crash cannot leave a partial file."""
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _atomic_write_json(path: Path, payload, *, indent=None):
    _atomic_write_bytes(
        path,
        json.dumps(payload, ensure_ascii=False, indent=indent).encode("utf-8"),
    )


def _atomic_save_npy(path: Path, value: np.ndarray):
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("wb") as fh:
            np.save(fh, value)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _save_picture(path: Path, image: np.ndarray, quality: int = 92):
    """7.6.19: the whole picture, or an OSError and no file."""
    done, data = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not done:
        raise OSError(f"{path.name}: the picture could not be encoded")
    try:
        path.write_bytes(data)
    except OSError:
        path.unlink(missing_ok=True)
        raise


def _free_id(prefix: str, folder: Path) -> str:
    """7.6.19: the time in milliseconds, moved on while it is taken: two pictures never share a name."""
    number = int(time.time() * 1000)
    while any((folder / f"{prefix}{number}{kind}").exists() for kind in (".json", ".jpg")):
        number += 1
    return f"{prefix}{number}"


def slugify(name: str) -> str:
    normalized = unicodedata.normalize("NFKC", name).strip().casefold()
    s = normalized
    for a, b in [("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")]:
        s = s.replace(a, b)
    # Strip accents from Latin characters while keeping the on-disk identifier ASCII.
    # Scripts without an ASCII representation get a stable,
    # name-derived suffix instead of all collapsing to the literal directory "person".
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    if s:
        return s
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:10]
    return f"person-{digest}"


def _same_name(a: str, b: str) -> bool:
    """Compare display names without treating Unicode composition or case as distinct."""
    return (
        unicodedata.normalize("NFKC", a).strip().casefold()
        == unicodedata.normalize("NFKC", b).strip().casefold()
    )


KEEP_PER_CAMERA = 3       # 7.6.14: the match score averages a person's three closest photos
CLEAN_UP_SIMILARITY = 0.90  # two photos this alike are one look; the same value as when adding


class Outdated(ValueError):
    def __init__(self):
        super().__init__("שחזור גיבוי נכשל ולא נשמר שינוי. הפעילו מחדש את FaceID ונסו שוב")


def _changes_people(method):
    """7.6.21: refused while the people in memory may not be those on the disk (see restore.py): saving
    one photo would write the wrong person's face data over the right ones."""
    @functools.wraps(method)
    def guarded(self, *args, **kwargs):
        with self._lock:
            self.refuse_if_outdated()
            return method(self, *args, **kwargs)
    return guarded


def rank_candidates(cache, embedding, top_k, limit=2):
    """Top-k cosine scores shared by the locked gallery and offline replay."""
    candidates = []
    for slug, entry in cache.items():
        if len(entry["files"]) == 0:
            continue
        sims = entry["emb"] @ embedding
        k = min(top_k, len(sims))
        score = float(np.sort(sims)[-k:].mean())
        candidates.append((slug, entry["name"], score))
    candidates.sort(key=lambda item: item[2], reverse=True)
    return candidates[:max(1, int(limit))]


class Gallery:
    dimensions = FACE_VECTOR_SIZE

    def __init__(self, data_dir: Path, top_k: int = 3, max_per_person: int = 40):
        self.persons_dir = data_dir / "persons"
        self.unknown_dir = data_dir / "unknowns"
        self.ignored_dir = data_dir / "ignored"
        self.persons_dir.mkdir(parents=True, exist_ok=True)
        self.unknown_dir.mkdir(parents=True, exist_ok=True)
        self.ignored_dir.mkdir(parents=True, exist_ok=True)
        self.top_k = max(1, int(top_k))
        self.max_per_person = int(max_per_person)  # 0 = unbegrenzt
        # The review queue is an inbox, not a second photo archive. Recognition
        # events remain in AuditStore even when their temporary review crop is pruned.
        self.review_queue_max_total = 200
        self.review_queue_max_per_cluster = 12
        self.review_queue_retention_days = 14
        self.review_queue_dedupe_days = 7
        self._lock = threading.RLock()
        self.assignment_lock = self._lock
        self.damaged = []  # 7.6.19: folders of people whose files cannot be read; they stay on the disk
        self.outdated = False   # 7.6.21: set by a restore that could not be undone completely
        self._cache = {}  # slug -> {"name":..., "emb": np.ndarray, "files": [...]}
        self._aside_logs = {}  # slug -> (file signature, entries); persons() asks on every page
        self._ign_emb = np.zeros((0, self.dimensions), dtype=np.float32)
        self._ign_ids: list[str] = []
        self._ign_groups: list[str] = []
        self.reload()

    def refuse_if_outdated(self):
        if self.outdated:
            raise Outdated()

    # ---------- Laden / Speichern ----------

    def reload(self):
        with self._lock:
            cache, damaged = {}, []     # 7.6.19: the present gallery stays until the new one is complete
            for pdir in sorted(self.persons_dir.iterdir()):
                if not pdir.is_dir():
                    continue
                meta_f = pdir / "meta.json"
                emb_f = pdir / "embeddings.npy"
                if not meta_f.exists() or not emb_f.exists():
                    continue
                try:
                    meta, emb = json.loads(meta_f.read_text(encoding="utf-8")), np.load(emb_f, allow_pickle=False)
                    if not (isinstance(meta, dict) and isinstance(meta.get("files", []), list) and emb.ndim == 2
                            and emb.shape[1] == self.dimensions and np.isfinite(emb).all()):
                        raise ValueError("unexpected content")
                except (ValueError, OSError, EOFError, TypeError) as exc:
                    # 7.6.19: one damaged person no longer stops FaceID; the health page names the folder.
                    log.error("The gallery folder of %s cannot be read and is left out: %s", pdir.name, exc)
                    damaged.append(pdir.name)
                    continue
                files, changed = self._repair_person(pdir, meta, emb)
                cache[pdir.name] = {
                    "name": meta.get("name", pdir.name),
                    "emb": emb,
                    "files": files,
                    "favorite": bool(meta.get("favorite", False)),
                    "watchlist": meta.get("watchlist", "normal"),
                    "notify_on_recognition": bool(meta.get("notify_on_recognition", False)),
                    # Herkunft je Foto (Kamera, Ereigniszeit) — fehlt bei Altbestand
                    "sources": dict(meta.get("sources", {})),
                }
                if changed:
                    _atomic_write_json(meta_f,
                        {**meta, "name": meta.get("name", pdir.name), "files": files,
                         "favorite": bool(meta.get("favorite", False))},
                        indent=1)
            embs, ids, groups = [], [], []
            for jf in sorted(self.ignored_dir.glob("*.json")):
                try:
                    m = json.loads(jf.read_text(encoding="utf-8"))
                    vector = np.asarray(m["embedding"], dtype=np.float32)
                    if vector.shape != (self.dimensions,) or not np.isfinite(vector).all():
                        raise ValueError("unexpected content")
                except (ValueError, OSError, KeyError, TypeError):
                    continue
                embs.append(vector)
                ids.append(jf.stem)
                groups.append(m.get("group"))
            ign_emb = np.stack(embs) if embs else np.zeros((0, self.dimensions), dtype=np.float32)
            # Migration: Anker ohne Gruppe greedy zuordnen (ähnlich -> selbe Gruppe)
            for i, grp in enumerate(groups):
                if grp:
                    continue
                sims = ign_emb @ ign_emb[i]
                cand = [(float(sims[j]), groups[j]) for j in range(len(ids)) if j != i and groups[j]]
                best = max(cand, default=(0.0, None))
                groups[i] = best[1] if best[0] >= 0.5 else f"g{ids[i]}"
                self._rewrite_ignored_meta(ids[i], {"group": groups[i]})
            # 7.6.21: last, so that an error above changes nothing here
            self._cache, self.damaged = cache, damaged
            self._ign_emb, self._ign_ids, self._ign_groups = ign_emb, ids, groups

    def _repair_person(self, pdir: Path, meta: dict, emb: "np.ndarray"):
        """Alt-Daten (vor v0.2.1) heilen: doppelte/fehlende Dateinamen 1:1 zu Embeddings
        machen. Embeddings bleiben unangetastet (Erkennung), nur die JPG/Namen werden
        konsistent. Gibt (files, changed) zurück."""
        files = list(meta.get("files", []))
        n = int(emb.shape[0])
        changed = False
        # Länge an Embeddings angleichen (Guard; sollte selten nötig sein)
        if len(files) < n:
            # 7.6.19: a save that was cut off leaves its photo in the folder, not yet in the list.
            spare = sorted(path.name for path in pdir.glob("*.jpg") if path.name not in files)
            files += spare if len(spare) == n - len(files) else [f"missing_{i}.jpg" for i in range(len(files), n)]
            changed = True
        elif len(files) > n:
            # 7.6.14: an interrupted set-aside saved the matrix without these photos, not yet the list.
            for fn in [e["file"] for e in self._aside_log(pdir.name)]:
                if len(files) > n and fn in files:
                    files.remove(fn)
            files = files[:n]
            changed = True
        # Dateinamen eindeutig machen; für Kollisionen das vorhandene JPG dieses Namens kopieren.
        # 7.6.19: a missing photo stays missing; another photo is never shown in its place.
        seen, out = set(), []
        for i, fn in enumerate(files):
            if fn in seen:
                src, stem, number = pdir / fn, Path(fn).stem.split("_dup")[0], 0
                fn = f"{stem}_dup{i}.jpg"
                while fn in seen or fn in files or (pdir / fn).exists():
                    number += 1
                    fn = f"{stem}_dup{i}_{number}.jpg"
                if src.exists():
                    shutil.copyfile(src, pdir / fn)
                changed = True
            seen.add(fn)
            out.append(fn)
        return out, changed

    @staticmethod
    def _most_redundant(emb: np.ndarray, removable=None) -> tuple[int, float]:
        """Choose the reference most similar to all others: a near-duplicate adds least.

        Unusual references (night/IR, a side angle) are kept. ``removable`` limits the choice
        to these indices. Returns the index and its mean similarity to the others."""
        count = len(emb)
        if count < 2:
            raise ValueError("need at least two photos to pick one to set aside")
        sims = emb @ emb.T
        np.fill_diagonal(sims, 0.0)
        mean_sim = sims.sum(axis=1) / (count - 1)
        choice = list(range(count)) if removable is None else list(removable)
        drop = choice[int(np.argmax(mean_sim[choice]))]
        return drop, float(mean_sim[drop])

    @staticmethod
    def _spare(entry, active) -> list[int]:
        """7.6.14: the photos FaceID may set aside by itself: never one of a camera's last three
        (photos without a camera count as one group)."""
        sources = entry.get("sources") or {}
        camera = {i: (sources.get(entry["files"][i]) or {}).get("camera") or "" for i in active}
        count = Counter(camera.values())
        return [i for i in active if count[camera[i]] > KEEP_PER_CAMERA]

    def _over_limit(self, entry, keep_last: bool = False) -> list[tuple]:
        """What goes over the per-person limit. With few photos of many cameras that may be nothing."""
        active, drops = list(range(len(entry["files"]))), []
        while self.max_per_person and len(active) > self.max_per_person:
            spare = self._spare(entry, active)
            if keep_last:
                spare = [i for i in spare if i != len(entry["files"]) - 1]
            if not spare:
                break
            at, mean_sim = self._most_redundant(entry["emb"][active], [active.index(i) for i in spare])
            drops.append((active.pop(at), mean_sim, "over the per-person photo limit — most similar to your other photos", ""))
        return drops

    def _trimmed_dir(self, slug: str) -> Path:
        d = self.persons_dir / slug / "_trimmed"
        d.mkdir(exist_ok=True)
        return d

    def _aside_log(self, slug: str) -> list:
        """The set-aside photos' log, read again only when it changed."""
        path = self.persons_dir / slug / "_trimmed" / "log.json"
        try:
            stat = path.stat()
            signature = stat.st_mtime_ns, stat.st_size, stat.st_ino
            cached = self._aside_logs.get(slug)
            if cached is None or cached[0] != signature:
                cached = self._aside_logs[slug] = signature, json.loads(path.read_text(encoding="utf-8"))
            return cached[1]
        except (json.JSONDecodeError, OSError):
            return []

    @_changes_people
    def _set_aside(self, slug: str, drops: list[tuple]) -> int:
        """7.6.14: the one way out of the gallery that FaceID takes: (index, mean similarity, reason,
        partner) each. The photo and its log entry are in place before the gallery lets go of it, so
        nothing is lost when this fails or stops halfway. Only a person deletes a set-aside photo."""
        if not drops:
            return 0
        entry, pdir, folder = self._cache[slug], self.persons_dir / slug, self._trimmed_dir(slug)
        gone, before, placed = {drop[0] for drop in drops}, self._aside_log(slug), []
        names = [entry["files"][i] for i in sorted(gone)]
        sources = entry.get("sources") or {}
        rows = [{"file": entry["files"][i], "ts": time.time(), "mean_sim": round(mean_sim, 3),
                 "reason": reason, "partner": partner,
                 **({"source": sources[entry["files"][i]]} if entry["files"][i] in sources else {}),
                 "embedding": [round(float(v), 6) for v in entry["emb"][i]]}
                for i, mean_sim, reason, partner in reversed(drops)]
        keep = [i for i in range(len(entry["files"])) if i not in gone]
        after = {**entry, "files": [entry["files"][i] for i in keep], "emb": entry["emb"][keep],
                 "sources": {name: source for name, source in sources.items() if name not in names}}
        try:
            for name in names:
                if (pdir / name).exists():
                    (folder / name).unlink(missing_ok=True)
                    try:
                        os.link(pdir / name, folder / name)
                    except OSError:         # a file system without hard links
                        shutil.copyfile(pdir / name, folder / name)
                    placed.append(folder / name)
            _atomic_write_json(folder / "log.json", rows + [e for e in before if e["file"] not in names])
            self._persist(slug, after)
        except BaseException:
            self._persist(slug)             # if this fails too, the next start sorts it out from the log
            _atomic_write_json(folder / "log.json", before)
            for path in placed:
                path.unlink(missing_ok=True)
            raise
        entry.update(after)
        for path in (pdir / name for name in names):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                log.warning("A set-aside photo's first copy could not be removed: %s", path.name)
        return len(names)

    def trimmed(self, slug: str):
        td = self.persons_dir / slug / "_trimmed"
        log = self._aside_log(slug)
        with self._lock:
            entry = self._cache.get(slug)
            act_emb = entry["emb"] if entry else np.zeros((0, self.dimensions), dtype=np.float32)
            act_files = list(entry["files"]) if entry else []
        out = []
        for e in log:
            if e["file"] in act_files or not (td / e["file"]).exists():
                continue
            similar = []
            partner = e.get("partner") or ""
            emb = e.get("embedding")
            sims = act_emb @ np.array(emb, dtype=np.float32) if (emb and len(act_files)) else None
            seen = set()
            if partner and partner in act_files:
                sc = float(sims[act_files.index(partner)]) if sims is not None else 0.0
                similar.append({"file": partner, "score": round(sc, 2), "partner": True})
                seen.add(partner)
            if sims is not None:
                # die ähnlichsten aktiven Fotos — mit Wert, damit sichtbar ist, ob es sich
                # um echte Dubletten (hoch) oder nur dieselbe Person (mittel) handelt
                for i in np.argsort(-sims)[:3]:
                    f = act_files[i]
                    if f not in seen:
                        similar.append({"file": f, "score": round(float(sims[i]), 2), "partner": False})
                        seen.add(f)
            out.append({"file": e["file"], "ts": e.get("ts", 0), "mean_sim": e.get("mean_sim"),
                        "reason": e.get("reason", ""), "similar": similar,
                        "partner": partner,
                        "kind": ("same_image" if "same image" in e.get("reason", "")
                                 else "near_dup" if "near-duplicate" in e.get("reason", "")
                                 else "limit")})
        return out

    @_changes_people
    def restore_trimmed(self, slug: str, fname: str) -> bool:
        """Getrimmtes Foto zurück in die Galerie holen (Cap wird dabei NICHT erzwungen)."""
        with self._lock:
            entry = self._cache.get(slug)
            td = self.persons_dir / slug / "_trimmed"
            log_f = td / "log.json"
            if entry is None or not log_f.exists():
                return False
            rows = json.loads(log_f.read_text(encoding="utf-8"))
            rec = next((e for e in rows if e["file"] == fname), None)
            if rec is None or fname in entry["files"] or not (td / fname).exists():
                return False
            # The gallery has it before the log forgets it: an interruption loses nothing.
            shutil.copyfile(td / fname, self.persons_dir / slug / fname)
            entry["emb"] = np.vstack([entry["emb"], np.array(rec["embedding"], dtype=np.float32)[None, :]])
            entry["files"].append(fname)
            if rec.get("source"):
                entry.setdefault("sources", {})[fname] = rec["source"]
            self._persist(slug)
            _atomic_write_json(log_f, [e for e in rows if e["file"] != fname])
            (td / fname).unlink(missing_ok=True)
            return True

    @_changes_people
    def delete_trimmed(self, slug: str, fname: str):
        td = self.persons_dir / slug / "_trimmed"
        log_f = td / "log.json"
        (td / fname).unlink(missing_ok=True)
        if log_f.exists():
            try:
                log = [e for e in json.loads(log_f.read_text(encoding="utf-8")) if e["file"] != fname]
                _atomic_write_json(log_f, log)
            except (json.JSONDecodeError, OSError):
                pass

    @_changes_people
    def clear_trimmed(self, slug: str) -> int:
        td = self.persons_dir / slug / "_trimmed"
        if not td.exists():
            return 0
        n = 0
        for f in td.glob("*.jpg"):
            f.unlink(missing_ok=True); n += 1
        (td / "log.json").unlink(missing_ok=True)
        return n

    def _persist(self, slug: str, entry: dict | None = None):
        pdir = self.persons_dir / slug
        entry = entry or self._cache[slug]
        _atomic_save_npy(pdir / "embeddings.npy", entry["emb"])
        _atomic_write_json(
            pdir / "meta.json",
            {"name": entry["name"], "files": entry["files"],
             "favorite": bool(entry.get("favorite", False)),
             "watchlist": entry.get("watchlist", "normal"),
             "notify_on_recognition": bool(entry.get("notify_on_recognition", False)),
             "sources": entry.get("sources", {})},
            indent=1,
        )

    # ---------- Personen ----------

    def has_person(self, slug):
        """Check the same membership as persons() without loading trim logs."""
        with self._lock:
            return slug in self._cache

    def persons(self):
        with self._lock:
            people = {
                slug: {"name": e["name"], "count": len(e["files"]), "files": list(e["files"]),
                       "favorite": bool(e.get("favorite", False)),
                       "watchlist": e.get("watchlist", "normal"),
                       "notify_on_recognition": bool(e.get("notify_on_recognition", False)),
                       "sources": dict(e.get("sources", {}))}
                for slug, e in self._cache.items()
            }
        for slug, person in people.items():     # recognition does not wait for this part
            person["trimmed"] = self.trimmed(slug)
        return people

    def alert_policy(self, name):
        """Read cached policy without loading photo lists or discarded-photo logs."""
        with self._lock:
            person = next((entry for entry in self._cache.values() if entry["name"] == name), {})
            return {"watchlist": person.get("watchlist", "normal"),
                    "notify_on_recognition": bool(person.get("notify_on_recognition", False))}

    @_changes_people
    def set_alert_policy(self, slug, *, watchlist=None, notify_on_recognition=None):
        with self._lock:
            if slug not in self._cache:
                return False
            if watchlist is not None:
                if watchlist not in {"normal", "white", "black"}:
                    raise ValueError("Invalid watchlist")
                self._cache[slug]["watchlist"] = watchlist
            if notify_on_recognition is not None:
                self._cache[slug]["notify_on_recognition"] = bool(notify_on_recognition)
            self._persist(slug)
            return True

    @_changes_people
    def set_favorite(self, slug: str, fav: bool) -> bool:
        with self._lock:
            entry = self._cache.get(slug)
            if entry is None:
                return False
            entry["favorite"] = bool(fav)
            self._persist(slug)
            return True

    @_changes_people
    def rename_person(self, slug: str, name: str) -> bool:
        name = str(name).strip()
        if not name or len(name) > 100:
            raise ValueError("name must contain 1-100 characters")
        with self._lock:
            entry = self._cache.get(slug)
            if entry is None:
                return False
            duplicate = any(
                key != slug and _same_name(value["name"], name)
                for key, value in self._cache.items()
            )
            if duplicate:
                raise ValueError("another person already uses this name")
            entry["name"] = name
            self._persist(slug)
            return True

    def embeddings(self, slug: str) -> np.ndarray:
        """Return a detached reference snapshot for safe photo selection."""
        with self._lock:
            entry = self._cache.get(slug)
            if entry is None:
                raise KeyError(slug)
            return entry["emb"].copy()

    @_changes_people
    def create_person(self, name: str) -> str:
        slug = slugify(name)
        with self._lock:
            # Creating the same display name again is idempotent, even if an older
            # version used a different slugging scheme for it.
            for existing_slug, entry in self._cache.items():
                if _same_name(entry["name"], name):
                    return existing_slug

            # Different names can legitimately have the same ASCII projection
            # ("Alex" / "Alex!", or names from different non-Latin scripts). Never
            # silently turn such a request into the already-existing person.
            if slug in self._cache or (self.persons_dir / slug).exists():
                digest = hashlib.sha256(
                    unicodedata.normalize("NFKC", name).strip().casefold().encode("utf-8")
                ).hexdigest()[:10]
                base = f"{slug}-{digest}"
                slug = base
                suffix = 2
                while slug in self._cache or (self.persons_dir / slug).exists():
                    slug = f"{base}-{suffix}"
                    suffix += 1
            pdir = self.persons_dir / slug
            pdir.mkdir(exist_ok=True)
            self._cache[slug] = {"name": name, "emb": np.zeros((0, self.dimensions), dtype=np.float32),
                                 "files": [], "favorite": False, "sources": {}}
            self._persist(slug)
        return slug

    @_changes_people
    def add_face(self, slug: str, crop_bgr: np.ndarray, embedding: np.ndarray,
                 source: dict | None = None) -> str:
        """Gesichts-Crop + Embedding einer Person hinzufügen.

        ``source`` haelt fest, woher das Foto stammt (Kamera, Ereigniszeit). Ohne diese
        Angabe laesst sich spaeter nicht sagen, ob eine Person nur an einer Kamera
        vertreten ist — siehe scripts/coverage.py."""
        with self._lock:
            if slug not in self._cache:
                raise KeyError(slug)
            if embedding.shape != (self.dimensions,) or not np.isfinite(embedding).all():
                raise ValueError("Incompatible face signature")
            entry = self._cache[slug]
            path = self.persons_dir / slug / f"{int(time.time() * 1000)}_{len(entry['files'])}.jpg"
            while path.exists():
                path = path.with_name(f"{path.stem}_1.jpg")
            fname = path.name
            # 7.6.19: the photo first; the gallery knows it only when photo, vector and list are saved.
            _save_picture(path, crop_bgr)
            after = {**entry, "files": [*entry["files"], fname],
                     "emb": np.vstack([entry["emb"], embedding.astype(np.float32)[None, :]]),
                     "sources": {**(entry.get("sources") or {}),
                                 **({fname: {k: v for k, v in source.items() if v is not None}} if source else {})}}
            try:
                self._persist(slug, after)
            except BaseException:
                path.unlink(missing_ok=True)
                self._persist(slug)
                raise
            entry.update(after)
            try:
                self._set_aside(slug, self._over_limit(entry, keep_last=True))
            except OSError:
                log.exception("A photo over the limit could not be set aside; it stays in use")
            return fname

    def enforce_cap_all(self) -> int:
        """Alle Personen sofort auf max_per_person trimmen (z. B. nach Cap-Senkung im
        Settings-Tab). Ausgemusterte Fotos wandern nach _trimmed. Gibt Anzahl zurück."""
        total = 0
        with self._lock:
            for slug, entry in self._cache.items():
                try:
                    total += self._set_aside(slug, self._over_limit(entry))
                except OSError:
                    log.exception("Photos over the limit could not be set aside; they stay in use")
        return total

    @staticmethod
    def _dhash(path, size: int = 8):
        """Perceptual hash — erkennt visuell identische Bilddateien unabhaengig vom
        Erkennungsmodell (z.B. zweimal hochgeladen, oder Alt-Artefakte)."""
        img = cv2.cvtColor(path, cv2.COLOR_BGR2GRAY) if isinstance(path, np.ndarray) else cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
        if img is None:
            return None
        img = cv2.resize(img, (size + 1, size))
        return (img[:, 1:] > img[:, :-1]).flatten()

    def _duplicates(self, slug: str, threshold: float) -> tuple[list, list]:
        """7.6.14: what a clean-up sets aside, the same for its preview: (copies of one image file,
        photos at least this alike that are not among the last three of their camera)."""
        entry = self._cache[slug]
        files, emb, sources = entry["files"], entry["emb"], entry.get("sources") or {}
        active, copies, similar = list(range(len(files))), [], []
        groups = {}
        for i in active:
            try:
                digest = hashlib.sha256((self.persons_dir / slug / files[i]).read_bytes()).digest()
            except OSError:
                continue
            groups.setdefault(digest, []).append(i)
        for group in groups.values():
            # The one that knows its camera stays, before an old "_dup" repair copy or a later one.
            group.sort(key=lambda i: (not (sources.get(files[i]) or {}).get("camera"), "_dup" in files[i], i))
            for i in group[1:]:
                copies.append((i, 1.0, "same image as another photo — cannot be judged as its own reference", files[group[0]]))
                active.remove(i)
        sims = emb @ emb.T
        np.fill_diagonal(sims, -1.0)
        while len(active) > 1:
            spare = set(self._spare(entry, active))
            sub = sims[np.ix_(active, active)].copy()
            fixed = [k for k, i in enumerate(active) if i not in spare]
            sub[np.ix_(fixed, fixed)] = -1.0        # neither may go
            a, b = (active[int(k)] for k in np.unravel_index(int(np.argmax(sub)), sub.shape))
            if sims[a, b] < threshold:
                break
            mean = {i: float(sum(sims[i, j] for j in active if j != i) / (len(active) - 1)) for i in (a, b)}
            drop = max((i for i in (a, b) if i in spare), key=lambda i: mean[i])
            similar.append((drop, mean[drop], "near-duplicate of another photo — no added value for recognition",
                            files[b if drop == a else a]))
            active.remove(drop)
        return copies, similar

    def clean_up(self, threshold: float = CLEAN_UP_SIMILARITY, dry_run: bool = False) -> tuple[int, int]:
        """Set duplicates aside for everybody: (identical images, very similar faces)."""
        same = alike = 0
        for slug in list(self._cache):
            with self._lock:        # person by person: a recognition waits for one of them at most
                if slug not in self._cache:
                    continue
                copies, similar = self._duplicates(slug, threshold)
                if not dry_run:
                    self._set_aside(slug, copies + similar)
            same, alike = same + len(copies), alike + len(similar)
        return same, alike

    @_changes_people
    def delete_face(self, slug: str, fname: str):
        with self._lock:
            entry = self._cache[slug]
            if fname not in entry["files"]:
                return
            idx = entry["files"].index(fname)
            entry["files"].pop(idx)
            entry["emb"] = np.delete(entry["emb"], idx, axis=0)
            (self.persons_dir / slug / fname).unlink(missing_ok=True)
            self._persist(slug)

    def set_aside_face(self, slug: str, fname: str, reason: str) -> bool:
        """Move a reviewed reference to the reversible set-aside area."""
        with self._lock:
            entry = self._cache.get(slug)
            if entry is None or fname not in entry["files"]:
                return False
            self._set_aside(slug, [(entry["files"].index(fname), 0.0,
                                    (reason or "set aside by the gallery coach")[:240], "")])
            return True

    @_changes_people
    def unassign_face(self, slug: str, fname: str) -> bool:
        """Gesicht aus einer Person entfernen und zurück in die Unknown-Queue legen."""
        with self._lock:
            entry = self._cache.get(slug)
            if entry is None or fname not in entry["files"]:
                return False
            idx = entry["files"].index(fname)
            emb = entry["emb"][idx]
            uid = _free_id("u", self.unknown_dir)
            (self.persons_dir / slug / fname).rename(self.unknown_dir / f"{uid}.jpg")
            _atomic_write_json(
                self.unknown_dir / f"{uid}.json",
                {"camera": "", "event_id": "", "removed_from": entry["name"],
                 "ts": time.time(), "embedding": [round(float(v), 6) for v in emb]},
            )
            entry["files"].pop(idx)
            entry["emb"] = np.delete(entry["emb"], idx, axis=0)
            self._persist(slug)
            return True

    @_changes_people
    def delete_person(self, slug: str):
        with self._lock:
            entry = self._cache.pop(slug, None)
            if entry is None:
                return
            pdir = self.persons_dir / slug
            shutil.rmtree(pdir)

    # ---------- Matching ----------

    def match(self, embedding: np.ndarray):
        """-> (slug, name, score) der besten Person oder (None, None, best_score).
        Score = Mittel der Top-k Ähnlichkeiten pro Person (statt Max) — eine Person
        mit vielen Referenzbildern gewinnt Grenzfälle nicht mehr per Einzel-Ausreißer."""
        candidates = self.match_candidates(embedding, limit=1)
        return candidates[0] if candidates else (None, None, 0.0)

    def match_candidates(self, embedding: np.ndarray, limit: int = 2):
        """Return the best people in score order so callers can enforce a margin."""
        with self._lock:
            return rank_candidates(self._cache, embedding, self.top_k, limit)

    # ---------- Ignore-Liste (Negativ-Anker) ----------

    def _rewrite_ignored_meta(self, iid: str, updates: dict):
        jf = self.ignored_dir / f"{iid}.json"
        try:
            m = json.loads(jf.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        m.update(updates)
        _atomic_write_json(jf, m)

    def set_ignored_group(self, ids: list, group: str) -> int:
        """Anker in eine andere Gruppe verschieben / Gruppen zusammenlegen."""
        with self._lock:
            n = 0
            for iid in ids:
                if iid in self._ign_ids:
                    self._ign_groups[self._ign_ids.index(iid)] = group
                    self._rewrite_ignored_meta(iid, {"group": group})
                    n += 1
            return n

    def assign_ignored(self, ids: list, slug: str) -> int:
        """Anker als Referenzbilder einer echten Person übernehmen (z. B. falsch Ignorierte)."""
        n = 0
        for iid in ids:
            jf = self.ignored_dir / f"{iid}.json"
            img_f = self.ignored_dir / f"{iid}.jpg"
            if not jf.exists() or not img_f.exists():
                continue
            meta = json.loads(jf.read_text(encoding="utf-8"))
            crop = cv2.imread(str(img_f))
            if crop is None:
                continue
            self.add_face(slug, crop, np.array(meta["embedding"], dtype=np.float32),
                          source={"camera": meta.get("camera"),
                                  "event_ts": meta.get("event_ts") or meta.get("ts")})
            self.delete_ignored(iid)
            n += 1
        return n

    def match_ignored(self, embedding: np.ndarray) -> float:
        """Höchste Ähnlichkeit zu einem ignorierten Gesicht (0.0 wenn Liste leer)."""
        return self.match_ignored_detail(embedding)[0]

    def match_ignored_detail(self, embedding: np.ndarray):
        """Return score, anchor id and persistent group for the best ignore match."""
        with self._lock:
            if len(self._ign_ids) == 0:
                return 0.0, None, None
            sims = self._ign_emb @ embedding
            idx = int(np.argmax(sims))
            return float(sims[idx]), self._ign_ids[idx], self._ign_groups[idx]

    def ignore_unknown(self, uid: str, group: str | None = None) -> bool:
        """Unknown in die Ignore-Liste verschieben: nie mehr melden/zuordnen/vorlegen."""
        with self._lock:
            jf = self.unknown_dir / f"{uid}.json"
            img = self.unknown_dir / f"{uid}.jpg"
            if not jf.exists() or not img.exists():
                return False
            meta = json.loads(jf.read_text(encoding="utf-8"))
            iid = f"i{uid.lstrip('ui')}"
            if (self.ignored_dir / f"{iid}.json").exists():
                iid = _free_id("i", self.ignored_dir)
            img.rename(self.ignored_dir / f"{iid}.jpg")
            grp = group or f"g{iid}"
            payload = {k: v for k, v in meta.items() if k in ("camera", "ts", "embedding")}
            payload["group"] = grp
            _atomic_write_json(self.ignored_dir / f"{iid}.json", payload)
            jf.unlink()
            (self.unknown_dir / f"{uid}_full.jpg").unlink(missing_ok=True)
            self._ign_emb = np.vstack([self._ign_emb, np.array(meta["embedding"], dtype=np.float32)[None, :]])
            self._ign_ids.append(iid)
            self._ign_groups.append(grp)
            return True

    @_changes_people
    def ignore_person(self, slug: str) -> int:
        """Ganze Person in die Ignore-Liste überführen (alle Bilder werden Negativ-Anker)."""
        with self._lock:
            entry = self._cache.pop(slug, None)
            if entry is None:
                return 0
            n = 0
            grp = f"g{int(time.time() * 1000)}"
            for fname, emb in zip(list(entry["files"]), entry["emb"]):
                iid = f"i{int(time.time() * 1000)}_{n}"
                src = self.persons_dir / slug / fname
                if not src.exists():
                    continue
                src.rename(self.ignored_dir / f"{iid}.jpg")
                _atomic_write_json(
                    self.ignored_dir / f"{iid}.json",
                    {"camera": "", "ts": time.time(), "from_person": entry["name"],
                     "group": grp, "embedding": [round(float(v), 6) for v in emb]},
                )
                self._ign_emb = np.vstack([self._ign_emb, np.array(emb, dtype=np.float32)[None, :]])
                self._ign_ids.append(iid)
                self._ign_groups.append(grp)
                n += 1
            shutil.rmtree(self.persons_dir / slug)
            return n

    def add_ignore_anchor(self, crop_bgr: np.ndarray, embedding: np.ndarray, novelty_max: float = 0.8):
        """Bestätigten Ignore-Match als zusätzlichen Anker lernen — aber nur, wenn er eine
        neue Erscheinungsform abdeckt (nicht fast identisch zu einem bestehenden Anker)."""
        with self._lock:
            if len(self._ign_ids) == 0:
                return None
            sims = self._ign_emb @ embedding
            if float(np.max(sims)) >= novelty_max:
                return None
            grp = self._ign_groups[int(np.argmax(sims))]  # lernt in die Gruppe des besten Ankers
            iid = f"i{int(time.time() * 1000)}_{len(self._ign_ids)}"
            try:
                _save_picture(self.ignored_dir / f"{iid}.jpg", crop_bgr)
            except OSError:
                log.exception("An ignored face's picture could not be saved; it is not learned")
                return None
            _atomic_write_json(
                self.ignored_dir / f"{iid}.json",
                {"camera": "", "ts": time.time(), "auto": True, "group": grp,
                 "embedding": [round(float(v), 6) for v in embedding]},
            )
            self._ign_emb = np.vstack([self._ign_emb, embedding.astype(np.float32)[None, :]])
            self._ign_ids.append(iid)
            self._ign_groups.append(grp)
            return iid

    def ignored(self):
        out = []
        for jf in sorted(self.ignored_dir.glob("*.json"), reverse=True):
            try:
                m = json.loads(jf.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            out.append({"id": jf.stem, "camera": m.get("camera", ""), "ts": m.get("ts", 0),
                        "auto": bool(m.get("auto"))})
        return out

    def ignored_clusters(self, eps: float = 0.45):
        """Ignore-Anker nach ihrer persistenten Gruppe bündeln (vom User kuratierbar;
        Auto-Anker lernen in die Gruppe ihres besten Matches)."""
        clusters: dict[str, list] = {}
        for jf in sorted(self.ignored_dir.glob("*.json"), reverse=True):
            try:
                m = json.loads(jf.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            grp = m.get("group") or f"g{jf.stem}"
            clusters.setdefault(grp, []).append(
                {"id": jf.stem, "ts": m.get("ts", 0), "auto": bool(m.get("auto")),
                 "from_person": m.get("from_person", ""), "group": grp})
        return sorted(clusters.values(), key=len, reverse=True)

    def restore_ignored(self, iid: str) -> bool:
        """Ignoriertes Gesicht zurück in die Review-Queue."""
        with self._lock:
            jf = self.ignored_dir / f"{iid}.json"
            img = self.ignored_dir / f"{iid}.jpg"
            if not jf.exists() or not img.exists():
                return False
            meta = json.loads(jf.read_text(encoding="utf-8"))
            uid = _free_id("u", self.unknown_dir)
            img.rename(self.unknown_dir / f"{uid}.jpg")
            meta.update(ts=time.time(), event_id="", restored=True)
            _atomic_write_json(self.unknown_dir / f"{uid}.json", meta)
            jf.unlink()
            self._drop_ignored(iid)
            return True

    def delete_ignored(self, iid: str):
        with self._lock:
            (self.ignored_dir / f"{iid}.json").unlink(missing_ok=True)
            (self.ignored_dir / f"{iid}.jpg").unlink(missing_ok=True)
            self._drop_ignored(iid)

    def _drop_ignored(self, iid: str):
        if iid in self._ign_ids:
            idx = self._ign_ids.index(iid)
            self._ign_ids.pop(idx)
            self._ign_groups.pop(idx)
            self._ign_emb = np.delete(self._ign_emb, idx, axis=0)

    # ---------- Unbekannte ----------

    def save_unknown(self, crop_bgr: np.ndarray, embedding: np.ndarray, meta: dict,
                     dedupe_sim: float = 0.75, full_bgr: np.ndarray | None = None):
        """Store one useful review sample while the durable event stays in AuditStore."""
        with self._lock:
            now = time.time()
            for jf in self.unknown_dir.glob("*.json"):
                try:
                    m = json.loads(jf.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue
                if now - m.get("ts", 0) < self.review_queue_dedupe_days * 86400:
                    sim = float(np.dot(np.array(m["embedding"], dtype=np.float32), embedding))
                    if sim > dedupe_sim:
                        return None
            uid = _free_id("u", self.unknown_dir)
            try:
                _save_picture(self.unknown_dir / f"{uid}.jpg", crop_bgr)
            except OSError:
                log.exception("A picture for the review queue could not be saved")
                return None
            if full_bgr is not None:
                try:
                    _save_picture(self.unknown_dir / f"{uid}_full.jpg", full_bgr, 85)
                except OSError:
                    log.exception("The whole picture of a review sample could not be saved")
            meta = dict(meta, ts=now, embedding=[round(float(v), 6) for v in embedding])
            _atomic_write_json(self.unknown_dir / f"{uid}.json", meta)
        self.prune_unknown_queue()
        return uid

    def _delete_unknown_files(self, uid: str):
        with self._lock:
            (self.unknown_dir / f"{uid}.json").unlink(missing_ok=True)
            (self.unknown_dir / f"{uid}.jpg").unlink(missing_ok=True)
            (self.unknown_dir / f"{uid}_full.jpg").unlink(missing_ok=True)

    def prune_unknown_queue(self) -> dict:
        """Bound the review inbox by age, representative cluster and global size.

        Only temporary review crops are removed. Audit events, scores, timestamps,
        evidence retention and statistics are deliberately untouched.
        """
        with self._lock:
            now = time.time()
            entries = []
            removed = {"expired": 0, "duplicate_event": 0, "cluster_cap": 0, "global_cap": 0}
            seen_events = set()
            for jf in sorted(self.unknown_dir.glob("*.json"), reverse=True):
                try:
                    meta = json.loads(jf.read_text(encoding="utf-8"))
                    emb = np.array(meta["embedding"], dtype=np.float32)
                except (json.JSONDecodeError, OSError, KeyError, ValueError):
                    self._delete_unknown_files(jf.stem)
                    removed["expired"] += 1
                    continue
                ts = float(meta.get("ts") or 0)
                if self.review_queue_retention_days > 0 and now - ts > self.review_queue_retention_days * 86400:
                    self._delete_unknown_files(jf.stem); removed["expired"] += 1; continue
                event_id = str(meta.get("event_id") or "")
                if event_id and event_id in seen_events:
                    self._delete_unknown_files(jf.stem); removed["duplicate_event"] += 1; continue
                if event_id:
                    seen_events.add(event_id)
                entries.append({"id": jf.stem, "meta": meta, "emb": emb, "ts": ts})

            # Known-person suggestions are naturally one task. Remaining faces are
            # greedily grouped by cosine similarity so every identity keeps a small,
            # varied set instead of one image per hour forever.
            groups: list[list[dict]] = []
            known: dict[str, list[dict]] = {}
            unknown: list[dict] = []
            for item in entries:
                guess = str(item["meta"].get("guess") or "").strip()
                if guess:
                    known.setdefault(guess.casefold(), []).append(item)
                else:
                    unknown.append(item)
            groups.extend(known.values())
            unknown_groups: list[list[dict]] = []
            for item in unknown:
                target = next((group for group in unknown_groups
                               if float(np.dot(group[0]["emb"], item["emb"])) >= 0.78), None)
                if target is None:
                    unknown_groups.append([item])
                else:
                    target.append(item)
            groups.extend(unknown_groups)

            kept_groups: list[list[dict]] = []
            for group in groups:
                group.sort(key=lambda row: row["ts"], reverse=True)
                keep = group[:max(1, self.review_queue_max_per_cluster)]
                kept_groups.append(keep)
                for item in group[len(keep):]:
                    self._delete_unknown_files(item["id"]); removed["cluster_cap"] += 1

            # Round-robin across identities prevents a busy doorway or one resident
            # from consuming the complete queue.
            globally_kept = []
            for index in range(max((len(group) for group in kept_groups), default=0)):
                for group in kept_groups:
                    if index < len(group):
                        globally_kept.append(group[index])
            for item in globally_kept[max(1, self.review_queue_max_total):]:
                self._delete_unknown_files(item["id"]); removed["global_cap"] += 1
            return {
                **removed,
                "removed": sum(removed.values()),
                "remaining": min(len(globally_kept), max(1, self.review_queue_max_total)),
                "policy": {
                    "max_total": max(1, self.review_queue_max_total),
                    "max_per_identity": max(1, self.review_queue_max_per_cluster),
                    "retention_days": max(1, self.review_queue_retention_days),
                    "dedupe_days": max(1, self.review_queue_dedupe_days),
                },
            }

    def unknowns(self):
        out = []
        for jf in sorted(self.unknown_dir.glob("*.json"), reverse=True):
            try:
                m = json.loads(jf.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(m, dict):
                continue
            try:
                embedding = np.asarray(m.get("embedding"), dtype=np.float32)
                if embedding.shape != (self.dimensions,) or not np.isfinite(embedding).all() or np.linalg.norm(embedding) < 1e-6:
                    embedding = None
            except (TypeError, ValueError):
                embedding = None
            out.append({"id": jf.stem, **{k: v for k, v in m.items() if k != "embedding"},
                        "has_full": (self.unknown_dir / f"{jf.stem}_full.jpg").exists(),
                        "embedding": embedding})
        return out

    def unknown_clusters(self, eps: float = 0.45):
        """Unknowns per DBSCAN über Cosine-Distanz gruppieren (der Immich-Trick)."""
        items = self.unknowns()
        if not items:
            return []
        from sklearn.cluster import DBSCAN

        unclustered = [[{k: v for k, v in it.items() if k != "embedding"}]
                       for it in items if it["embedding"] is None]
        items = [it for it in items if it["embedding"] is not None]
        if not items:
            return unclustered
        X = np.stack([it["embedding"] for it in items])
        labels = DBSCAN(eps=eps, min_samples=1, metric="cosine").fit(X).labels_
        clusters = {}
        for it, lb in zip(items, labels):
            it.pop("embedding")
            clusters.setdefault(int(lb), []).append(it)
        return sorted(list(clusters.values()) + unclustered, key=len, reverse=True)

    @staticmethod
    def valid_unknown_id(uid: str) -> bool:
        return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", uid))

    def prepare_unknown_enrollment(self, uid: str):
        """Validate the already-selected camera face; never detect another face in its crop."""
        if not self.valid_unknown_id(uid):
            return None, "invalid_id"
        jf = self.unknown_dir / f"{uid}.json"
        image = self.unknown_dir / f"{uid}.jpg"
        if not jf.is_file() or not image.is_file():
            return None, "missing"
        try:
            meta = json.loads(jf.read_text(encoding="utf-8"))
            candidate, reason = self.prepare_reference(cv2.imread(str(image)), meta["embedding"])
        except (OSError, ValueError, TypeError, KeyError):
            return None, "invalid_embedding"
        if candidate is not None:
            candidate.update(meta=meta, image=image)
        return candidate, reason

    def prepare_reference(self, crop, embedding):
        """One quality policy for explicitly selected camera reference images."""
        try:
            embedding = np.asarray(embedding, dtype=np.float32)
            norm = float(np.linalg.norm(embedding))
            if embedding.shape != (self.dimensions,) or not np.isfinite(embedding).all() or not np.isfinite(norm) or norm < 1e-6:
                return None, "invalid_embedding"
            embedding = embedding / norm
        except (OSError, ValueError, TypeError, KeyError):
            return None, "invalid_embedding"
        if crop is None or crop.size == 0:
            return None, "unreadable_image"
        if min(crop.shape[:2]) < 60:
            return None, "too_small"
        from .gallery_coach import _image_metrics
        sharpness, illumination = _image_metrics(crop)
        if sharpness < 0.3:
            return None, "blurred"
        if illumination < 0.35:
            return None, "poor_illumination"
        return {"crop": crop, "embedding": embedding, "quality": {"sharpness": sharpness,
                "illumination": illumination, "face_px": min(crop.shape[:2])}}, "eligible"

    @_changes_people
    def enroll_unknown(self, uid: str, slug: str, candidate=None) -> str:
        with self._lock:
            if candidate is None:
                candidate, reason = self.prepare_unknown_enrollment(uid)
                if candidate is None:
                    return reason
            meta = candidate["meta"]
            status, _ = self.add_reference(slug, candidate, source={
                "camera": meta.get("camera"), "event_ts": meta.get("event_ts") or meta.get("ts"),
                "event_id": meta.get("event_id"), "enrollment": "camera_review"})
            self.discard_unknown(uid)
            return status

    def reference_duplicate(self, slug, candidate):
        """Apply the enrollment duplicate gate to previews and saved photos."""
        with self._lock:
            entry = self._cache[slug]
            embedding = candidate["embedding"]
            duplicate = bool(len(entry["emb"]) and np.max(entry["emb"] @ embedding) >= 0.90)
            image_hash = self._dhash(candidate["crop"])
            if not duplicate and image_hash is not None:
                for fname in entry["files"]:
                    existing_hash = self._dhash(self.persons_dir / slug / fname)
                    if existing_hash is not None and np.count_nonzero(image_hash != existing_hash) <= 2:
                        duplicate = True
                        break
            return duplicate

    def add_reference(self, slug, candidate, source=None):
        """Add an approved reference once; return its actual addition status."""
        with self._lock:
            embedding = candidate["embedding"]
            if self.reference_duplicate(slug, candidate):
                return "duplicate", None
            filename = self.add_face(slug, candidate["crop"], embedding,
                                     source={**(source or {}), "quality": candidate["quality"]})
            return "learned", filename

    def assign_unknown(self, uid: str, slug: str):
        return self.enroll_unknown(uid, slug) == "learned"

    def refresh_guesses(self):
        """Verbleibende Unknowns gegen die aktuelle Galerie neu bewerten (nach Zuordnungen)."""
        with self._lock:
            for jf in self.unknown_dir.glob("*.json"):
                try:
                    m = json.loads(jf.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue
                try:
                    embedding = np.asarray(m["embedding"], dtype=np.float32)
                    if embedding.shape != (self.dimensions,) or not np.isfinite(embedding).all():
                        continue
                except (KeyError, TypeError, ValueError):
                    continue
                _, name, score = self.match(embedding)
                m["guess"], m["guess_score"] = name, round(float(score), 3)
                _atomic_write_json(jf, m)

    def discard_unknown(self, uid: str):
        self._delete_unknown_files(uid)
