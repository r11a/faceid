"""Personen-Galerie: pro Person ein Ordner mit Gesichts-Crops + Embedding-Matrix.

Matching per Cosine-Similarity (Embeddings sind L2-normiert -> Dot-Product).
Kein Training, kein Overfitting: jedes Bild ist ein eigener Vergleichspunkt.
"""
import json
import hashlib
import unicodedata
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

import cv2
import numpy as np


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


class Gallery:
    def __init__(self, data_dir: Path, top_k: int = 3, max_per_person: int = 40):
        self.persons_dir = data_dir / "persons"
        self.unknown_dir = data_dir / "unknowns"
        self.ignored_dir = data_dir / "ignored"
        self.persons_dir.mkdir(parents=True, exist_ok=True)
        self.unknown_dir.mkdir(parents=True, exist_ok=True)
        self.ignored_dir.mkdir(parents=True, exist_ok=True)
        self.top_k = max(1, int(top_k))
        self.max_per_person = int(max_per_person)  # 0 = unbegrenzt
        self.trimmed_keep = 10  # wie viele beiseitegelegte Fotos je Person aufgehoben werden
        self.dedupe_threshold = 0.65  # ab hier gilt ein Foto als Duplikat (Hover-Highlight + Dedup)
        # The review queue is an inbox, not a second photo archive. Recognition
        # events remain in AuditStore even when their temporary review crop is pruned.
        self.review_queue_max_total = 200
        self.review_queue_max_per_cluster = 12
        self.review_queue_retention_days = 14
        self.review_queue_dedupe_days = 7
        self._lock = threading.RLock()
        self.assignment_lock = self._lock
        self._cache = {}  # slug -> {"name":..., "emb": np.ndarray, "files": [...]}
        self._ign_emb = np.zeros((0, 512), dtype=np.float32)
        self._ign_ids: list[str] = []
        self._ign_groups: list[str] = []
        self.reload()

    # ---------- Laden / Speichern ----------

    def reload(self):
        with self._lock:
            self._cache = {}
            for pdir in sorted(self.persons_dir.iterdir()):
                if not pdir.is_dir():
                    continue
                meta_f = pdir / "meta.json"
                emb_f = pdir / "embeddings.npy"
                if not meta_f.exists() or not emb_f.exists():
                    continue
                meta = json.loads(meta_f.read_text(encoding="utf-8"))
                emb = np.load(emb_f)
                files, changed = self._repair_person(pdir, meta, emb)
                self._cache[pdir.name] = {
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
                except (json.JSONDecodeError, OSError):
                    continue
                embs.append(m["embedding"])
                ids.append(jf.stem)
                groups.append(m.get("group"))
            self._ign_emb = np.array(embs, dtype=np.float32) if embs else np.zeros((0, 512), dtype=np.float32)
            self._ign_ids = ids
            # Migration: Anker ohne Gruppe greedy zuordnen (ähnlich -> selbe Gruppe)
            for i, grp in enumerate(groups):
                if grp:
                    continue
                sims = self._ign_emb @ self._ign_emb[i]
                cand = [(float(sims[j]), groups[j]) for j in range(len(ids)) if j != i and groups[j]]
                best = max(cand, default=(0.0, None))
                groups[i] = best[1] if best[0] >= 0.5 else f"g{ids[i]}"
                self._rewrite_ignored_meta(ids[i], {"group": groups[i]})
            self._ign_groups = groups

    def _repair_person(self, pdir: Path, meta: dict, emb: "np.ndarray"):
        """Alt-Daten (vor v0.2.1) heilen: doppelte/fehlende Dateinamen 1:1 zu Embeddings
        machen. Embeddings bleiben unangetastet (Erkennung), nur die JPG/Namen werden
        konsistent. Gibt (files, changed) zurück."""
        files = list(meta.get("files", []))
        n = int(emb.shape[0])
        changed = False
        # Länge an Embeddings angleichen (Guard; sollte selten nötig sein)
        if len(files) < n:
            files += [f"missing_{i}.jpg" for i in range(len(files), n)]
            changed = True
        elif len(files) > n:
            files = files[:n]
            changed = True
        # Dateinamen eindeutig machen; für Kollisionen vorhandenes JPG kopieren
        seen, out = set(), []
        for i, fn in enumerate(files):
            src = pdir / fn
            if fn in seen or not src.exists():
                stem = Path(fn).stem.split("_dup")[0]
                new = f"{stem}_dup{i}.jpg"
                while new in seen or (pdir / new).exists():
                    new = f"{stem}_dup{i}_{len(seen)}.jpg"
                # Bildquelle: das (überlebende) JPG dieses Namens, sonst irgendein vorhandenes
                real = src if src.exists() else next((pdir / o for o in files if (pdir / o).exists()), None)
                if real is not None and real.exists():
                    shutil.copyfile(real, pdir / new)
                fn = new
                changed = True
            seen.add(fn)
            out.append(fn)
        return out, changed

    @staticmethod
    def _most_isolated(emb: np.ndarray, k: int = 5, keep_last: bool = False) -> tuple[int, float]:
        """Choose the least supported reference by mean similarity to its nearest neighbors."""
        count = len(emb)
        if count < 2:
            raise ValueError("need at least two photos to pick one to set aside")
        sims = emb @ emb.T
        np.fill_diagonal(sims, -np.inf)
        neighbors = max(1, min(k, count - 1))
        support = np.partition(sims, -neighbors, axis=1)[:, -neighbors:].mean(axis=1)
        drop = int(np.argmin(support[:-1] if keep_last else support))
        # The trim log records similarity to all other references.
        sims[drop, drop] = 0.0
        return drop, float(sims[drop].sum() / (count - 1))

    def _trimmed_dir(self, slug: str) -> Path:
        d = self.persons_dir / slug / "_trimmed"
        d.mkdir(exist_ok=True)
        return d

    def _trim_face(self, slug: str, fname: str, emb, mean_sim: float, reason: str = "over the per-person photo limit — least similar to your other photos", partner: str = ""):
        td = self._trimmed_dir(slug)
        source = self._cache[slug].get("sources", {}).get(fname)
        src = self.persons_dir / slug / fname
        if src.exists():
            src.rename(td / fname)
        log_f = td / "log.json"
        try:
            log = json.loads(log_f.read_text(encoding="utf-8")) if log_f.exists() else []
        except (json.JSONDecodeError, OSError):
            log = []
        log.insert(0, {"file": fname, "ts": time.time(), "mean_sim": round(mean_sim, 3),
                       "reason": reason, "partner": partner,
                       **({"source": source} if source else {}),
                       "embedding": [round(float(v), 6) for v in emb]})
        # Getrimmt-Ordner begrenzen: nur die neuesten trimmed_keep aufheben, Rest löschen
        keep = self.trimmed_keep if self.trimmed_keep and self.trimmed_keep > 0 else len(log)
        for old in log[keep:]:
            (td / old["file"]).unlink(missing_ok=True)
        log = log[:keep]
        _atomic_write_json(log_f, log)

    def trimmed(self, slug: str):
        td = self.persons_dir / slug / "_trimmed"
        log_f = td / "log.json"
        if not log_f.exists():
            return []
        try:
            log = json.loads(log_f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []
        entry = self._cache.get(slug)
        act_emb = entry["emb"] if entry else np.zeros((0, 512), dtype=np.float32)
        act_files = entry["files"] if entry else []
        out = []
        for e in log:
            if not (td / e["file"]).exists():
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

    def restore_trimmed(self, slug: str, fname: str) -> bool:
        """Getrimmtes Foto zurück in die Galerie holen (Cap wird dabei NICHT erzwungen)."""
        with self._lock:
            entry = self._cache.get(slug)
            td = self.persons_dir / slug / "_trimmed"
            log_f = td / "log.json"
            if entry is None or not log_f.exists():
                return False
            log = json.loads(log_f.read_text(encoding="utf-8"))
            rec = next((e for e in log if e["file"] == fname), None)
            if rec is None or not (td / fname).exists():
                return False
            (td / fname).rename(self.persons_dir / slug / fname)
            entry["emb"] = np.vstack([entry["emb"], np.array(rec["embedding"], dtype=np.float32)[None, :]])
            entry["files"].append(fname)
            if rec.get("source"):
                entry.setdefault("sources", {})[fname] = rec["source"]
            log = [e for e in log if e["file"] != fname]
            _atomic_write_json(log_f, log)
            self._persist(slug)
            return True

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

    def clear_trimmed(self, slug: str) -> int:
        td = self.persons_dir / slug / "_trimmed"
        if not td.exists():
            return 0
        n = 0
        for f in td.glob("*.jpg"):
            f.unlink(missing_ok=True); n += 1
        (td / "log.json").unlink(missing_ok=True)
        return n

    def _persist(self, slug: str):
        pdir = self.persons_dir / slug
        entry = self._cache[slug]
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

    def persons(self):
        with self._lock:
            return {
                slug: {"name": e["name"], "count": len(e["files"]), "files": list(e["files"]),
                       "favorite": bool(e.get("favorite", False)),
                       "watchlist": e.get("watchlist", "normal"),
                       "notify_on_recognition": bool(e.get("notify_on_recognition", False)),
                       "sources": dict(e.get("sources", {})),
                       "trimmed": self.trimmed(slug)}
                for slug, e in self._cache.items()
            }

    def alert_policy(self, name):
        """Read cached policy without loading photo lists or discarded-photo logs."""
        with self._lock:
            person = next((entry for entry in self._cache.values() if entry["name"] == name), {})
            return {"watchlist": person.get("watchlist", "normal"),
                    "notify_on_recognition": bool(person.get("notify_on_recognition", False))}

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

    def set_favorite(self, slug: str, fav: bool) -> bool:
        with self._lock:
            entry = self._cache.get(slug)
            if entry is None:
                return False
            entry["favorite"] = bool(fav)
            self._persist(slug)
            return True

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
            self._cache[slug] = {"name": name, "emb": np.zeros((0, 512), dtype=np.float32),
                                 "files": [], "favorite": False, "sources": {}}
            self._persist(slug)
        return slug

    def add_face(self, slug: str, crop_bgr: np.ndarray, embedding: np.ndarray,
                 source: dict | None = None) -> str:
        """Gesichts-Crop + Embedding einer Person hinzufügen.

        ``source`` haelt fest, woher das Foto stammt (Kamera, Ereigniszeit). Ohne diese
        Angabe laesst sich spaeter nicht sagen, ob eine Person nur an einer Kamera
        vertreten ist — siehe scripts/coverage.py."""
        with self._lock:
            if slug not in self._cache:
                raise KeyError(slug)
            entry = self._cache[slug]
            fname = f"{int(time.time() * 1000)}_{len(entry['files'])}.jpg"  # Suffix gegen ms-Kollisionen
            cv2.imwrite(str(self.persons_dir / slug / fname), crop_bgr, [cv2.IMWRITE_JPEG_QUALITY, 92])
            entry["emb"] = np.vstack([entry["emb"], embedding.astype(np.float32)[None, :]])
            entry["files"].append(fname)
            if source:
                entry.setdefault("sources", {})[fname] = {
                    k: v for k, v in source.items() if v is not None}
            if self.max_per_person and len(entry["files"]) > self.max_per_person:
                drop, mean_sim = self._most_isolated(entry["emb"], keep_last=True)
                self._trim_face(slug, entry["files"][drop], entry["emb"][drop], mean_sim)
                entry.get("sources", {}).pop(entry["files"][drop], None)
                entry["files"].pop(drop)
                entry["emb"] = np.delete(entry["emb"], drop, axis=0)
            self._persist(slug)
            return fname

    def enforce_cap_all(self) -> int:
        """Alle Personen sofort auf max_per_person trimmen (z. B. nach Cap-Senkung im
        Settings-Tab). Ausgemusterte Fotos wandern nach _trimmed. Gibt Anzahl zurück."""
        if not self.max_per_person:
            return 0
        total = 0
        with self._lock:
            for slug, entry in self._cache.items():
                while len(entry["files"]) > self.max_per_person:
                    drop, mean_sim = self._most_isolated(entry["emb"])
                    self._trim_face(slug, entry["files"][drop], entry["emb"][drop], mean_sim)
                    entry.get("sources", {}).pop(entry["files"][drop], None)
                    entry["files"].pop(drop)
                    entry["emb"] = np.delete(entry["emb"], drop, axis=0)
                    total += 1
                self._persist(slug)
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

    def deduplicate_pixels(self, slug: str, max_hamming: int = 2, dry_run: bool = False) -> int:
        """Bild-Dubletten entfernen: Fotos, deren BILD praktisch identisch zu einem
        anderen ist. Das kommt vor, wenn dasselbe Foto zweimal landet — dann zeigen zwei
        Kacheln dasselbe Gesicht, obwohl die hinterlegten Merkmale verschieden sind.
        Solche Referenzen sind nicht beurteilbar und fliegen raus."""
        with self._lock:
            entry = self._cache.get(slug)
            if entry is None:
                return 0
            pdir = self.persons_dir / slug
            hashes = {}
            for f in entry["files"]:
                h = self._dhash(pdir / f)
                if h is not None:
                    hashes[f] = h
            drop = set()
            names = list(hashes)
            for a in range(len(names)):
                if names[a] in drop:
                    continue
                for b in range(a + 1, len(names)):
                    if names[b] in drop:
                        continue
                    if int((hashes[names[a]] != hashes[names[b]]).sum()) <= max_hamming:
                        # das spaeter hinzugefuegte (bzw. _dup-Artefakt) weicht
                        loser = names[b] if "_dup" not in names[a] else names[a]
                        drop.add(loser)
            if dry_run:
                return len(drop)
            moved = 0
            for fname in list(drop):
                if fname not in entry["files"]:
                    continue
                i = entry["files"].index(fname)
                self._trim_face(slug, fname, entry["emb"][i], 1.0,
                                reason="same image as another photo — cannot be judged as its own reference",
                                partner=next((n for n in names if n not in drop and
                                              int((hashes[n] != hashes[fname]).sum()) <= max_hamming), ""))
                entry["files"].pop(i)
                entry["emb"] = np.delete(entry["emb"], i, axis=0)
                moved += 1
            if moved:
                self._persist(slug)
            return moved

    def deduplicate_pixels_all(self, max_hamming: int = 2, dry_run: bool = False) -> int:
        return sum(self.deduplicate_pixels(s, max_hamming, dry_run) for s in list(self._cache.keys()))

    def deduplicate_person(self, slug: str, threshold: float = None, dry_run: bool = False) -> int:
        """Nahezu identische Fotos (Cosine >= threshold) beiseitelegen — sie bringen der
        Erkennung nichts. Von jedem zu ähnlichen Paar geht das redundantere. dry_run zählt
        nur (verschiebt nichts). Läuft, bis kein Paar mehr über der Schwelle liegt."""
        if threshold is None:
            threshold = self.dedupe_threshold
        with self._lock:
            entry = self._cache.get(slug)
            if entry is None:
                return 0
            if dry_run:
                # Simulation auf Kopie: aktive-Maske, ohne Dateien anzufassen
                emb = entry["emb"]
                active = np.ones(emb.shape[0], dtype=bool)
                removed = 0
                while active.sum() > 1:
                    ai = np.where(active)[0]
                    sub = emb[ai]
                    sims = sub @ sub.T
                    np.fill_diagonal(sims, -1.0)
                    p = int(np.argmax(sims))
                    r, c = np.unravel_index(p, sims.shape)
                    if sims[r, c] < threshold:
                        break
                    mean = sims.mean(axis=1)  # sub-mean
                    drop_local = r if mean[r] >= mean[c] else c
                    active[ai[drop_local]] = False
                    removed += 1
                return removed
            moved = 0
            while len(entry["files"]) > 1:
                sims = entry["emb"] @ entry["emb"].T
                np.fill_diagonal(sims, 0.0)
                i, jx = np.unravel_index(int(np.argmax(sims)), sims.shape)
                if sims[i, jx] < threshold:
                    break
                mean = sims.mean(axis=1)
                drop = i if mean[i] >= mean[jx] else jx
                keeper = jx if drop == i else i
                self._trim_face(slug, entry["files"][drop], entry["emb"][drop], float(mean[drop]),
                                reason="near-duplicate of another photo — no added value for recognition",
                                partner=entry["files"][keeper])
                entry["files"].pop(drop)
                entry["emb"] = np.delete(entry["emb"], drop, axis=0)
                moved += 1
            if moved:
                self._persist(slug)
            return moved

    def deduplicate_all(self, threshold: float = None, dry_run: bool = False) -> int:
        return sum(self.deduplicate_person(s, threshold, dry_run) for s in list(self._cache.keys()))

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
            idx = entry["files"].index(fname)
            emb = entry["emb"][idx]
            self._trim_face(
                slug, fname, emb, 0.0,
                reason=(reason or "set aside by the gallery coach")[:240],
            )
            entry.get("sources", {}).pop(fname, None)
            entry["files"].pop(idx)
            entry["emb"] = np.delete(entry["emb"], idx, axis=0)
            self._persist(slug)
            return True

    def unassign_face(self, slug: str, fname: str) -> bool:
        """Gesicht aus einer Person entfernen und zurück in die Unknown-Queue legen."""
        with self._lock:
            entry = self._cache.get(slug)
            if entry is None or fname not in entry["files"]:
                return False
            idx = entry["files"].index(fname)
            emb = entry["emb"][idx]
            uid = f"u{int(time.time() * 1000)}"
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
            candidates = []
            for slug, e in self._cache.items():
                if len(e["files"]) == 0:
                    continue
                sims = e["emb"] @ embedding
                k = min(self.top_k, len(sims))
                score = float(np.sort(sims)[-k:].mean())
                candidates.append((slug, e["name"], score))
            candidates.sort(key=lambda item: item[2], reverse=True)
            return candidates[:max(1, int(limit))]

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
            cv2.imwrite(str(self.ignored_dir / f"{iid}.jpg"), crop_bgr, [cv2.IMWRITE_JPEG_QUALITY, 92])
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
            uid = f"u{int(time.time() * 1000)}"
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
            uid = f"u{int(now * 1000)}"
            cv2.imwrite(str(self.unknown_dir / f"{uid}.jpg"), crop_bgr, [cv2.IMWRITE_JPEG_QUALITY, 92])
            if full_bgr is not None:
                cv2.imwrite(str(self.unknown_dir / f"{uid}_full.jpg"), full_bgr, [cv2.IMWRITE_JPEG_QUALITY, 85])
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
                if embedding.shape != (512,) or not np.isfinite(embedding).all() or np.linalg.norm(embedding) < 1e-6:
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
            if embedding.shape != (512,) or not np.isfinite(embedding).all() or not np.isfinite(norm) or norm < 1e-6:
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
                    if embedding.shape != (512,) or not np.isfinite(embedding).all():
                        continue
                except (KeyError, TypeError, ValueError):
                    continue
                _, name, score = self.match(embedding)
                m["guess"], m["guess_score"] = name, round(float(score), 3)
                _atomic_write_json(jf, m)

    def discard_unknown(self, uid: str):
        self._delete_unknown_files(uid)
