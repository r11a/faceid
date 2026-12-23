"""Review-UI + JSON-API: Personen verwalten, Unknown-Cluster zuordnen, letzte Erkennungen."""
import base64
import io
import json
import logging
import math
import secrets
import sqlite3
import tarfile
import threading
import time
from pathlib import Path

import cv2
import numpy as np
import requests
from fastapi import FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from . import edition, logbuffer, recorder_api
from .engine import FaceEngine, crop_face, find_face_padded
from .gallery import CLEAN_UP_SIMILARITY, _atomic_write_json
from .backup_util import build_backup_gz, write_backup_file, prune_backups, validate_backup_dir
from .calibration import UNKNOWN_LABEL, build_calibration_report
from .gallery_coach import add_door_coverage, gallery_coach_report
from .quality import measure_face_quality
from .event_sources import is_local_sighting
from .entry_review import register_entry_review
from .frigate_api import camera_frame_bytes, sighting_recording_path
from .enrollment import choose_enrollment_face
from .face_search import register_face_routes
from .access1 import register_access1_routes
from .realtime import register_realtime_routes
from .alerting import register_alert_routes
from .acquisition_diagnostics import register_acquisition_routes
from .recognition_capture import emit as recognition_capture_emit, active as recognition_capture_active
from .camera_profiles import ProfilesUnreadable, profile_capture_fields
from .gallery import Outdated
from .camera_calibration import CameraCalibration, CalibrationUnavailable
from .image_delivery import ImageDelivery
from .bot_api import register as register_bot_routes, WEBHOOK_PATH as BOT_WEBHOOK_PATH
from pathlib import Path as _P

log = logging.getLogger("faceid.web")


class AssignBody(BaseModel):
    ids: list[str]
    person: str  # Slug einer bestehenden ODER Name einer neuen Person


class NameBody(BaseModel):
    name: str


class RenameBody(BaseModel):
    name: str


def build_app(cfg, engine, gallery, processor, data_dir: Path, static_dir: Path) -> FastAPI:
    app = FastAPI(title="FaceID")

    @app.exception_handler(sqlite3.OperationalError)
    async def history_busy(request, exc):
        # 7.6.11: a locked or busy history answers "try again" instead of an error page.
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            return JSONResponse(status_code=503, content={"detail": "history_busy"},
                                headers={"Retry-After": "2", "Cache-Control": "no-store"})
        log.exception("History query failed")
        return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})

    @app.exception_handler(ProfilesUnreadable)
    async def profiles_unreadable(request, exc):
        # 7.6.19: nothing is saved over a damaged settings file; the health page offers the way out.
        return JSONResponse(status_code=503, headers={"Cache-Control": "no-store"}, content={
            "detail": "קובץ הגדרות המצלמות פגום, ולכן לא נשמר דבר. אפשר לטפל בו בעמוד תקינות המערכת"})

    @app.exception_handler(Outdated)
    async def people_outdated(request, exc):
        return JSONResponse(status_code=409, headers={"Cache-Control": "no-store"}, content={"detail": str(exc)})
    # Standalone only: the local recorder (Frigate) control; no route in the add-on.
    recorder_api.register(app)
    # 7.2.0 (from 7.0.2): bounded review-image fetches and 160 px list thumbnails.
    image_delivery = ImageDelivery()
    app.add_event_handler('shutdown', image_delivery.close)
    camera_calibration = CameraCalibration(processor, engine)
    register_face_routes(app, processor, gallery, engine)
    register_access1_routes(app, processor, gallery, data_dir)
    register_realtime_routes(app, processor)
    register_alert_routes(app, processor, gallery)
    register_acquisition_routes(app, processor, static_dir)
    if not edition.standalone():
        # Telegram/WhatsApp need internet; Standalone runs offline. The bot modules stay
        # in the source for a later Standalone integration.
        register_bot_routes(app, cfg, engine, gallery, processor, data_dir)
    capture_previews: dict[str, tuple[float, bytes]] = {}
    capture_preview_lock = threading.Lock()

    # Optionales HTTP Basic Auth (config: faceid.auth.user/password). Als Middleware,
    # damit auch der /data-Static-Mount (Gesichtsbilder!) geschützt ist.
    auth = cfg["faceid"].get("auth") or {}
    if auth.get("user") and auth.get("password"):
        expected = base64.b64encode(f"{auth['user']}:{auth['password']}".encode()).decode()
        log.info("HTTP Basic Auth aktiv (User %s)", auth["user"])

        @app.middleware("http")
        async def basic_auth(request, call_next):
            if request.url.path == BOT_WEBHOOK_PATH:
                return await call_next(request)  # Exact provider endpoint verifies challenge/HMAC itself.
            header = request.headers.get("authorization", "")
            if header.startswith("Basic ") and secrets.compare_digest(header[6:], expected):
                return await call_next(request)
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="FaceID"'})

    from .access_control import register as register_roles
    register_roles(app, processor)

    @app.get("/media/{kind}/{item_path:path}")
    def media(kind: str, item_path: str):
        """Serve only gallery JPEGs; never expose embeddings, settings or backups."""
        if kind not in {"persons", "unknowns", "ignored", "guests"}:
            raise HTTPException(404, "Unknown media collection")
        base = (data_dir / kind).resolve()
        target = (base / item_path).resolve()
        if target.suffix.lower() not in {".jpg", ".jpeg"} or base not in target.parents:
            raise HTTPException(404, "Unknown media")
        if not target.is_file():
            raise HTTPException(404, "Unknown media")
        return FileResponse(target, headers={"Cache-Control": "private, max-age=300"})

    def _index_response():
        """Return HTML bytes directly so neither Starlette nor ingress can reuse an ETag."""
        return Response(
            content=(static_dir / "index.html").read_bytes(),
            media_type="text/html; charset=utf-8",
            headers={
                "Cache-Control": (
                    "no-store, no-cache, must-revalidate, proxy-revalidate, "
                    "max-age=0, s-maxage=0"
                ),
                "Pragma": "no-cache",
                "Expires": "0",
                "Surrogate-Control": "no-store",
                "X-FaceID-UI-Version": edition.build(),
            },
        )

    @app.get("/")
    def index():
        return _index_response()

    @app.get("/ui-{ui_version}")
    def versioned_index(ui_version: str):
        """Compatibility alias only; Home Assistant ingress always enters at root."""
        return _index_response()

    @app.get("/assets/{asset_path:path}")
    def ui_asset(asset_path: str):
        """Serve only the versioned frontend assets produced by Vite."""
        base = (static_dir / "assets").resolve()
        target = (base / asset_path).resolve()
        if base not in target.parents or not target.is_file():
            raise HTTPException(404, "Unknown UI asset")
        response = FileResponse(target)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/api/persons")
    def persons():
        return gallery.persons()

    @app.post("/api/persons")
    def create_person(body: NameBody):
        name = body.name.strip()
        if not name:
            raise HTTPException(400, "יש להזין שם")
        if any(person["name"].casefold() == name.casefold() for person in gallery.persons().values()):
            raise HTTPException(409, "כבר קיים אדם בשם הזה")
        return {"slug": gallery.create_person(name)}

    @app.patch("/api/persons/{slug}")
    def rename_person(slug: str, body: RenameBody):
        try:
            if not gallery.rename_person(slug, body.name):
                raise HTTPException(404, "Unknown person")
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True, "slug": slug, "name": body.name.strip()}

    @app.get("/api/users")
    def users_overview(compact: bool = False):
        if compact:
            # Linking a passage to a profile needs no gallery analysis or history totals.
            return {"users": [{"slug": slug, "name": p["name"], "count": p.get("count", 0)}
                              for slug, p in gallery.persons().items()]}
        coach = {
            item["slug"]: item for item in gallery_coach_report(gallery)["people"]
        }
        statistics = processor.audit.person_statistics() if processor.audit else {}
        rows = []
        for slug, person in gallery.persons().items():
            report = coach.get(slug, {})
            count = int(person.get("count", 0))
            if count == 0:
                state, label = "new", "אין תמונות ייחוס"
            else:
                state, label = "ready", "פעיל לזיהוי"
            quality_label = (
                "מומלץ לשפר חלק מהתמונות" if count and report.get("review_count", 0)
                else "מומלץ להוסיף זוויות" if 0 < count < 3 else None
            )
            files = person.get("files") or []
            rows.append({
                "slug": slug, "name": person["name"], "count": count,
                "photo": f"media/persons/{slug}/{files[0]}" if files else None,
                "favorite": bool(person.get("favorite")), "state": state,
                "watchlist": person.get("watchlist", "normal"),
                "notify_on_recognition": bool(person.get("notify_on_recognition")),
                "state_label": label, "quality_label": quality_label, "advice": report.get("advice", []),
                "statistics": statistics.get(person["name"], {}),
            })
        rows.sort(key=lambda item: (not item["favorite"], item["name"].casefold()))
        return {
            "users": rows, "recommended_photos": {"minimum": 5, "maximum": 10},
            "privacy": "Photos and face templates stay on this FaceID installation.",
        }

    @app.delete("/api/persons/{slug}")
    def delete_person(slug: str, purge_history: bool = False):
        person = gallery.persons().get(slug)
        if person is None:
            raise HTTPException(404, "Unknown person")
        gallery.delete_person(slug)
        removed_events = (
            processor.audit.delete_person_history(person["name"])
            if purge_history and processor.audit else 0
        )
        return {"ok": True, "removed_events": removed_events}

    class FavBody(BaseModel):
        favorite: bool

    @app.post("/api/persons/{slug}/favorite")
    def set_favorite(slug: str, body: FavBody):
        return {"ok": gallery.set_favorite(slug, body.favorite)}

    @app.post("/api/persons/{slug}/trimmed/{fname}/restore")
    def restore_trimmed(slug: str, fname: str):
        return {"ok": gallery.restore_trimmed(slug, fname)}

    @app.delete("/api/persons/{slug}/trimmed/{fname}")
    def delete_trimmed(slug: str, fname: str):
        gallery.delete_trimmed(slug, fname)
        return {"ok": True}

    @app.post("/api/persons/{slug}/trimmed/clear")
    def clear_trimmed(slug: str):
        return {"cleared": gallery.clear_trimmed(slug)}

    @app.post("/api/deduplicate")
    def deduplicate(body: dict = None):
        b = body or {}
        try:
            thr = float(b.get("threshold", CLEAN_UP_SIMILARITY))
        except (TypeError, ValueError):
            thr = math.nan
        if not 0.5 <= thr <= 0.95:
            raise HTTPException(400, "threshold must be between 0.50 and 0.95")
        dry = bool(b.get("dry_run", False))
        try:
            pix, emb = gallery.clean_up(thr, dry_run=dry)
        except OSError as exc:
            log.exception("Gallery clean-up stopped")
            raise HTTPException(503, "לא ניתן להעביר תמונות הצידה כרגע. אף תמונה לא אבדה. בדקו שיש מקום פנוי ונסו שוב") from exc
        key = "would_remove" if dry else "moved"
        return {key: pix + emb, "same_image": pix, "similar_face": emb, "threshold": thr}

    @app.delete("/api/persons/{slug}/faces/{fname}")
    def delete_face(slug: str, fname: str):
        gallery.delete_face(slug, fname)
        return {"ok": True}

    @app.post("/api/persons/{slug}/faces/{fname}/unassign")
    def unassign_face(slug: str, fname: str):
        ok = gallery.unassign_face(slug, fname)
        if ok:
            gallery.refresh_guesses()
        return {"ok": ok}

    @app.post("/api/persons/{slug}/ignore")
    def ignore_person(slug: str):
        """Person komplett auf die Ignore-Liste setzen (alle Bilder werden Negativ-Anker)."""
        n = gallery.ignore_person(slug)
        if n:
            gallery.refresh_guesses()
        return {"ignored_faces": n}

    def enrollment_preview(image, candidates: list[dict]) -> dict:
        """Return a bounded preview and normalized boxes for an explicit UI choice."""
        height, width = image.shape[:2]
        preview = image
        if max(height, width) > 960:
            scale = 960 / max(height, width)
            preview = cv2.resize(image, None, fx=scale, fy=scale)
        ok, encoded = cv2.imencode(".jpg", preview, [cv2.IMWRITE_JPEG_QUALITY, 82])
        boxes = []
        for item in candidates:
            left, top, right, bottom = item["bbox"]
            boxes.append({
                **item,
                "bbox": [left / width, top / height, right / width, bottom / height],
            })
        return {
            "preview": (
                "data:image/jpeg;base64," + base64.b64encode(encoded).decode("ascii")
                if ok else None
            ),
            "candidates": boxes,
        }

    @app.post("/api/persons/{slug}/photos")
    async def upload_photos(
        slug: str, files: list[UploadFile], face_index: int | None = None,
    ):
        """Fotos (z. B. aus der Foto-Library) hochladen: Gesicht extrahieren + einlernen."""
        if slug not in gallery.persons():
            raise HTTPException(404, "Unknown person")
        added, skipped, details = 0, [], []
        for upload_index, uf in enumerate(files):
            raw = await uf.read()
            img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                skipped.append(f"{uf.filename}: not an image")
                details.append({"file": uf.filename, "upload_index": upload_index, "status": "rejected", "message": "הקובץ אינו תמונה תקינה"})
                continue
            if max(img.shape[:2]) > 2000:  # Foto-Library-Bilder einkürzen, Detection reicht so
                s = 2000 / max(img.shape[:2])
                img = cv2.resize(img, None, fx=s, fy=s)
            faces = list(engine.faces(img))
            if not faces:
                padded_face, padded_image = find_face_padded(engine, img, min_px=60)
                if padded_face is not None:
                    img, faces = padded_image, [padded_face]
            selection = choose_enrollment_face(
                faces, gallery.embeddings(slug), requested_index=face_index,
                min_face_px=60,
            )
            if selection.reason == "invalid_selection":
                skipped.append(f"{uf.filename}: selected face is no longer available")
                details.append({
                    "file": uf.filename, "upload_index": upload_index,
                    "status": "rejected",
                    "message": "הפנים שנבחרו אינן זמינות עוד; נסו לבחור שוב",
                })
                continue
            if selection.reason == "needs_selection":
                skipped.append(f"{uf.filename}: choose one of the detected faces")
                details.append({
                    "file": uf.filename, "upload_index": upload_index,
                    "status": "needs_selection",
                    "message": "נמצאו כמה אנשים — בחרו את הפנים ששייכות לאדם הזה",
                    **enrollment_preview(img, selection.candidates),
                })
                continue
            face = selection.face
            if face is None:
                skipped.append(f"{uf.filename}: no face found")
                details.append({"file": uf.filename, "upload_index": upload_index, "status": "rejected", "message": "לא נמצאו פנים ברורות בגודל 60 פיקסלים לפחות"})
                continue
            quality = measure_face_quality(
                img, face, min_face_px=60,
                min_quality=max(0.32, processor.min_face_quality),
            )
            if not quality.usable:
                if quality.face_px < 60:
                    message = "הפנים קטנות מדי; השתמשו בתמונה קרובה יותר"
                elif quality.sharpness < .25:
                    message = "התמונה מטושטשת; נסו תמונה חדה יותר"
                elif quality.illumination < .25:
                    message = "התאורה קיצונית; נסו אור אחיד על הפנים"
                else:
                    message = "זווית הפנים או איכות התמונה אינן מתאימות"
                skipped.append(f"{uf.filename}: low quality")
                details.append({"file": uf.filename, "upload_index": upload_index, "status": "rejected", "message": message, "quality": quality.to_dict()})
                continue
            gallery.add_face(slug, crop_face(img, face.bbox), face.normed_embedding,
                             source={"camera": "upload"})
            added += 1
            details.append({
                "file": uf.filename, "upload_index": upload_index,
                "status": "added", "message": "התמונה נוספה",
                "selection": selection.reason, "quality": quality.to_dict(),
            })
        count = gallery.persons().get(slug, {}).get("count", 0)
        return {
            "added": added, "skipped": skipped, "details": details, "count": count,
            "ready": count > 0,
            "next_step": (
                "יש מספיק תמונות בסיסיות; עברו מול מצלמה ובדקו זיהויים"
                if count >= 5 else f"מומלץ להוסיף עוד {5 - count} תמונות מזוויות שונות"
            ),
        }

    @app.get("/api/unknowns")
    def unknowns():
        clusters = gallery.unknown_clusters(eps=float(cfg["faceid"].get("cluster_eps", 0.45)))
        frigate_url = str((cfg.get("frigate") or {}).get("url") or "").rstrip("/")
        for c in clusters:
            for u in c:
                if u.pop("has_full", False):
                    u["full_url"] = f"media/unknowns/{u['id']}_full.jpg"
                elif u.get("event_id") and frigate_url:
                    # Backfill-Bestand: Vollbild live aus Frigate (solange Event-Retention reicht)
                    u["full_url"] = f"{frigate_url}/api/events/{u['event_id']}/snapshot.jpg"
        return JSONResponse(clusters)

    @app.post("/api/unknowns/assign")
    def assign(body: AssignBody, request: Request):
        with gallery.assignment_lock:
            return _assign(body, request)

    def _assign(body, request):
        ids = list(dict.fromkeys(body.ids))[:1000]
        if not any((gallery.unknown_dir / f"{uid}.json").is_file()
                   and (gallery.unknown_dir / f"{uid}.jpg").is_file()
                   for uid in ids if gallery.valid_unknown_id(uid)):
            raise HTTPException(409, "התמונות כבר טופלו או שלא נבחרו פנים")
        person = body.person.strip()
        if not person or len(person) > 100:
            raise HTTPException(400, "יש להזין שם באורך 1–100 תווים")
        persons_now = gallery.persons()
        slug = person if person in persons_now else next(
            (key for key, item in persons_now.items() if item["name"] == person), None)
        reviewer = (request.headers.get("x-remote-user-name")
                    or request.headers.get("x-forwarded-user") or "operator")
        n = duplicates = 0
        results = []
        for uid in ids:
            candidate, reason = gallery.prepare_unknown_enrollment(uid)
            if candidate is None:
                results.append({"id": uid, "status": "skipped", "reason": reason})
                continue
            if slug is None:
                slug = gallery.create_person(person)
            name = gallery.persons()[slug]["name"]
            status = gallery.enroll_unknown(uid, slug, candidate)
            results.append({"id": uid, "status": status, "reason": status})
            if status == "learned":
                n += 1
            elif status == "duplicate":
                duplicates += 1
            if status in ("learned", "duplicate"):
                meta = candidate["meta"]
                if processor.audit is not None and meta.get("event_id"):
                    processor.audit.set_ground_truth(meta["event_id"], name, reviewer,
                                                     action="review_queue_enroll")
                if processor.set_sub_label and meta.get("event_id"):
                    processor.frigate.set_sub_label(meta["event_id"], name, 1.0)
        if n or duplicates:
            gallery.refresh_guesses()
        reference_count = gallery.persons()[slug]["count"] if slug else 0
        return {"assigned": n, "slug": slug, "gallery_photos_added": n,
                "duplicates": duplicates, "skipped": len(results) - n - duplicates,
                "results": results, "reference_count": reference_count,
                "ready": reference_count > 0}

    @app.post("/api/unknowns/resolve")
    def resolve_unknowns(body: AssignBody, request: Request):
        """Human-confirm queue events without turning every crop into gallery data."""
        with gallery.assignment_lock:
            return _resolve_unknowns(body, request)

    def _resolve_unknowns(body, request):
        persons_now = gallery.persons()
        if body.person in persons_now:
            name = persons_now[body.person]["name"]
        else:
            match = next((person["name"] for person in persons_now.values()
                          if person["name"] == body.person), None)
            if match is None:
                raise HTTPException(400, "Choose an existing person")
            name = match
        reviewer = (request.headers.get("x-remote-user-name")
                    or request.headers.get("x-forwarded-user") or "operator")
        resolved = labeled = 0
        for uid in list(dict.fromkeys(body.ids))[:1000]:
            if not gallery.valid_unknown_id(uid):
                continue
            jf = gallery.unknown_dir / f"{uid}.json"
            try:
                meta = json.loads(jf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            event_id = str(meta.get("event_id") or "")
            if event_id and processor.audit is not None:
                labeled += int(processor.audit.set_ground_truth(
                    event_id, name, reviewer, action="review_queue_resolve"
                ))
            if processor.set_sub_label and event_id:
                processor.frigate.set_sub_label(event_id, name, 1.0)
            gallery.discard_unknown(uid)
            resolved += 1
        return {"resolved": resolved, "labeled": labeled, "person": name,
                "gallery_photos_added": 0}

    @app.post("/api/unknowns/maintenance")
    def maintain_unknowns():
        return gallery.prune_unknown_queue()

    @app.get("/api/unknowns/policy")
    def unknown_queue_policy():
        return {
            "max_total": gallery.review_queue_max_total,
            "max_per_identity": gallery.review_queue_max_per_cluster,
            "retention_days": gallery.review_queue_retention_days,
            "dedupe_days": gallery.review_queue_dedupe_days,
            "evidence_max_total": (
                processor.audit.evidence_known_max
                + processor.audit.evidence_unknown_max
                if processor.audit is not None else 0
            ),
        }

    @app.post("/api/unknowns/auto_assign")
    def auto_assign(request: Request):
        """Confirm safe gallery matches without automatically learning references."""
        thr = float(cfg["faceid"].get("match_threshold", 0.5))
        assigned: dict[str, int] = {}
        with gallery.assignment_lock:
            for it in gallery.unknowns():
                if it["embedding"] is None:
                    continue
                slug, name, score = gallery.match(it["embedding"])
                if slug and score >= thr:
                    result = _resolve_unknowns(AssignBody(ids=[it["id"]], person=slug), request)
                    assigned[name] = assigned.get(name, 0) + result["resolved"]
            gallery.refresh_guesses()
        return {"assigned": assigned, "total": sum(assigned.values()), "gallery_photos_added": 0}

    @app.post("/api/unknowns/ignore")
    def ignore(body: AssignBody):
        """Gesichter auf die Ignore-Liste: nie mehr melden, zuordnen oder vorlegen.
        Alle Gesichter einer Aktion landen in derselben Gruppe."""
        import time as _t
        gid = f"g{int(_t.time() * 1000)}"
        n = sum(1 for uid in body.ids if gallery.ignore_unknown(uid, group=gid))
        return {"ignored": n}

    class MoveBody(BaseModel):
        ids: list[str]
        group: str

    @app.post("/api/ignored/move")
    def move_ignored(body: MoveBody):
        """Anker in eine andere Gruppe verschieben (auch: Gruppen zusammenlegen)."""
        return {"moved": gallery.set_ignored_group(body.ids, body.group)}

    @app.post("/api/ignored/assign")
    def assign_ignored(body: AssignBody):
        """Falsch ignorierte Gesichter direkt einer echten Person zuordnen."""
        persons_now = gallery.persons()
        slug = body.person if body.person in persons_now else gallery.create_person(body.person)
        n = gallery.assign_ignored(body.ids, slug)
        if n:
            gallery.refresh_guesses()
        return {"assigned": n, "slug": slug}

    @app.get("/api/ignored")
    def list_ignored():
        return JSONResponse(gallery.ignored_clusters(eps=float(cfg["faceid"].get("cluster_eps", 0.45))))

    @app.post("/api/ignored/restore")
    def restore_ignored(body: AssignBody):
        n = sum(1 for iid in body.ids if gallery.restore_ignored(iid))
        gallery.refresh_guesses()
        return {"restored": n}

    @app.post("/api/ignored/delete")
    def delete_ignored(body: AssignBody):
        for iid in body.ids:
            gallery.delete_ignored(iid)
        return {"ok": True}

    @app.post("/api/unknowns/discard")
    def discard(body: AssignBody):
        for uid in body.ids:
            gallery.discard_unknown(uid)
        return {"ok": True}

    backfill_file = data_dir / "learning_runs.json"
    try:
        backfill_state = json.loads(backfill_file.read_text("utf-8"))
        if not isinstance(backfill_state, dict):
            raise ValueError("not an object")
    except (OSError, ValueError, json.JSONDecodeError):
        backfill_state = {"running": False, "processed": 0, "total": 0,
                          "result": None, "days": 0, "history": []}
    if backfill_state.get("running"):
        backfill_state.update(running=False, status="interrupted",
                              result={"error": "FaceID restarted during this scan; start a new scan."})
    backfill_cancel = threading.Event()

    def save_backfill_state():
        _atomic_write_json(backfill_file, backfill_state, indent=1)

    class BackfillBody(BaseModel):
        days: int = 14

    @app.post("/api/backfill")
    def start_backfill(body: BackfillBody):
        from .setup_wizard import frigate_configured
        if not frigate_configured(cfg):
            raise HTTPException(409, "History scanning requires a configured Frigate connection")
        if backfill_state["running"]:
            raise HTTPException(409, "History scan already running")
        days = max(1, min(int(body.days), 60))
        backfill_cancel.clear()
        backfill_state.update(
            running=True, status="running", processed=0, total=0, result=None,
            days=days, run_id=f"learning-{int(time.time())}", started_ts=time.time(),
            ended_ts=None,
        )
        save_backfill_state()

        def progress(i, total):
            if backfill_cancel.is_set():
                raise InterruptedError("Scan cancelled by the operator")
            backfill_state.update(processed=i, total=total)
            if i % 10 == 0 or i == total:
                save_backfill_state()

        def worker():
            from .backfill import run_backfill
            try:
                stats = run_backfill(
                    engine, gallery, processor.frigate, cfg["frigate"]["url"], days=days,
                    tag=bool(cfg["faceid"].get("set_sub_label", False)),
                    match_thr=float(cfg["faceid"].get("match_threshold", 0.5)),
                    unknown_thr=float(cfg["faceid"].get("unknown_threshold", 0.35)),
                    match_margin=float(cfg["faceid"].get("match_margin", 0.08)),
                    min_confirmations=int(cfg["faceid"].get("min_confirmations", 2)),
                    ignore_thr=float(cfg["faceid"].get(
                        "ignore_threshold", cfg["faceid"].get("match_threshold", 0.5))),
                    ignore_margin=float(cfg["faceid"].get("ignore_margin", 0.12)),
                    progress=progress,
                    hires=bool(cfg["faceid"].get("hires_enroll", True)),
                    camera_enabled=processor.camera_enabled)
                backfill_state["result"] = stats
                backfill_state["status"] = "completed"
            except InterruptedError as e:
                backfill_state["status"] = "cancelled"
                backfill_state["result"] = {"error": str(e)}
            except Exception as e:
                log.exception("history scan failed")
                backfill_state["status"] = "failed"
                backfill_state["result"] = {"error": str(e)}
            finally:
                backfill_state["running"] = False
                backfill_state["ended_ts"] = time.time()
                history = list(backfill_state.get("history") or [])
                history.insert(0, {k: backfill_state.get(k) for k in (
                    "run_id", "status", "days", "processed", "total", "result",
                    "started_ts", "ended_ts",
                )})
                backfill_state["history"] = history[:10]
                save_backfill_state()

        threading.Thread(target=worker, daemon=True, name="faceid-backfill").start()
        return {"started": True, "days": days}

    @app.get("/api/backfill")
    def backfill_status():
        return backfill_state

    @app.post("/api/backfill/cancel")
    def cancel_backfill():
        if not backfill_state.get("running"):
            raise HTTPException(409, "No history scan is running")
        backfill_cancel.set()
        backfill_state["status"] = "cancelling"
        save_backfill_state()
        return {"ok": True, "status": "cancelling"}

    @app.delete("/api/backfill/runs/{run_id}")
    def delete_backfill_run(run_id: str):
        if backfill_state.get("run_id") == run_id and backfill_state.get("running"):
            raise HTTPException(409, "A running scan cannot be deleted")
        history = list(backfill_state.get("history") or [])
        kept = [row for row in history if row.get("run_id") != run_id]
        if len(kept) == len(history):
            raise HTTPException(404, "Learning run was not found")
        backfill_state["history"] = kept
        save_backfill_state()
        return {"ok": True}

    # Live-editierbare Einstellungen (Settings-Tab). Overlay in data/settings.json.
    SETTINGS_SPEC = {
        "match_threshold": (0.2, 0.9),
        "unknown_threshold": (0.1, 0.8),
        "match_margin": (0.0, 0.5),
        "suggest_threshold": (0.1, 0.9),
        "cluster_eps": (0.3, 0.8),
        "ignore_threshold": (0.1, 0.9),
        "ignore_margin": (0.0, 0.5),
    }
    BACKUP_SPEC = {"hires_enroll": bool, "backup_enabled": bool, "backup_hour": (0, 23), "backup_keep": (1, 90), "backup_dir": str}
    INT_SPEC = {"max_faces_per_person": (5, 100),
                "match_top_k": (1, 10), "min_confirmations": (1, 6)}
    settings_file = data_dir / "settings.json"

    def _apply_settings(updates: dict):
        f = cfg["faceid"]
        f.update(updates)
        # in processor/gallery gecachte Werte live nachziehen
        policy_updates = {}
        if "match_threshold" in updates: policy_updates["match_thr"] = float(updates["match_threshold"])
        if "unknown_threshold" in updates: policy_updates["unknown_thr"] = float(updates["unknown_threshold"])
        if "match_margin" in updates: policy_updates["match_margin"] = float(updates["match_margin"])
        if "ignore_threshold" in updates: policy_updates["ignore_thr"] = float(updates["ignore_threshold"])
        if "ignore_margin" in updates: policy_updates["ignore_margin"] = float(updates["ignore_margin"])
        if "min_confirmations" in updates: policy_updates["min_confirmations"] = int(updates["min_confirmations"])
        if policy_updates:
            processor.update_decision_policy(**policy_updates)
        trimmed = 0
        if "max_faces_per_person" in updates:
            gallery.max_per_person = int(updates["max_faces_per_person"])
            trimmed = gallery.enforce_cap_all()
        if "match_top_k" in updates:
            gallery.top_k = max(1, int(updates["match_top_k"]))
        if "hires_enroll" in updates:
            processor.hires_enroll = bool(updates["hires_enroll"])
        if "stream_lag_check" in updates:
            from . import live_frames
            live_frames.STRICT_LAG = updates["stream_lag_check"] == "strict"  # applies at each reconnect
            log.warning("Stream lag check set to %s (applies when each stream reconnects)",
                        "6.9.5 strict" if live_frames.STRICT_LAG else "6.9.4 drift following")
        # settings.json (nur die editierbaren Keys) persistieren
        keys = set(SETTINGS_SPEC) | set(BACKUP_SPEC) | set(INT_SPEC) | {"stream_lag_check"}
        overlay = {}
        if settings_file.exists():
            try: overlay = json.loads(settings_file.read_text())
            except (json.JSONDecodeError, OSError): overlay = {}
        overlay.update({k: v for k, v in updates.items() if k in keys})
        _atomic_write_json(settings_file, overlay, indent=1)
        return trimmed

    @app.get("/api/settings")
    def get_settings():
        f = cfg["faceid"]
        return {
            "thresholds": {k: float(f.get(k, {"match_threshold":0.5,"unknown_threshold":0.35,
                "match_margin":0.08,"suggest_threshold":0.40,"cluster_eps":0.55,
                "ignore_threshold":0.5,"ignore_margin":0.12}[k]))
                for k in SETTINGS_SPEC},
            "ranges": {k: v for k, v in SETTINGS_SPEC.items()},
            "backup": {"enabled": bool(f.get("backup_enabled", False)),
                       "hour": int(f.get("backup_hour", 3)),
                       "keep": int(f.get("backup_keep", 7)),
                       "dir": str(f.get("backup_dir") or "")},
            "max_faces_per_person": int(f.get("max_faces_per_person", 40)),
            "match_top_k": int(f.get("match_top_k", 3)),
            "min_confirmations": int(f.get("min_confirmations", 2)),
            "hires_enroll": bool(f.get("hires_enroll", True)),
            "stream_lag_check": "follow" if f.get("stream_lag_check") == "follow" else "strict",
        }

    # 7.6.17: what decides who is recognized at a door: changed by an administrator only.
    DOOR_SETTINGS = {"match_threshold": .5, "unknown_threshold": .35, "match_margin": .08, "match_top_k": 3,
                     "min_confirmations": 2, "stream_lag_check": "strict"}

    @app.post("/api/settings")
    async def post_settings(body: dict, request: Request):
        if any(key in body and body[key] != cfg["faceid"].get(key, default) for key, default in DOOR_SETTINGS.items()):
            from .access1_admin import require_pairing_admin
            await require_pairing_admin(request)
        return await run_in_threadpool(save_settings, body)

    def save_settings(body: dict):
        if body.get("backup_dir"):
            try:
                validate_backup_dir(data_dir, Path(body["backup_dir"]))
            except (OSError, ValueError) as exc:
                raise HTTPException(400, str(exc)) from exc
        updates = {}
        for k, (lo, hi) in SETTINGS_SPEC.items():
            if k in body:
                try: v = float(body[k])
                except (TypeError, ValueError): raise HTTPException(400, f"{k} not a number")
                updates[k] = min(max(v, lo), hi)
        for k, spec in BACKUP_SPEC.items():
            if k in body:
                if spec is bool: updates[k] = bool(body[k])
                elif spec is str: updates[k] = str(body[k] or "")
                else:
                    lo, hi = spec
                    updates[k] = min(max(int(body[k]), lo), hi)
        for k, (lo, hi) in INT_SPEC.items():
            if k in body:
                try: updates[k] = min(max(int(body[k]), lo), hi)
                except (TypeError, ValueError): raise HTTPException(400, f"{k} not an int")
        if "stream_lag_check" in body:
            # 6.9.9 test toggle: 6.9.4 drift following ("follow") or 6.9.5 strict check ("strict").
            value = body["stream_lag_check"]
            if value not in ("follow", "strict"):
                raise HTTPException(400, "stream_lag_check must be follow or strict")
            current = "follow" if cfg["faceid"].get("stream_lag_check") == "follow" else "strict"
            if value != current:
                updates["stream_lag_check"] = value
        effective_match = float(updates.get("match_threshold", cfg["faceid"].get("match_threshold", 0.5)))
        effective_unknown = float(updates.get("unknown_threshold", cfg["faceid"].get("unknown_threshold", 0.35)))
        if effective_unknown >= effective_match:
            raise HTTPException(400, "unknown_threshold must be lower than match_threshold")
        if int(updates.get("min_confirmations", processor.min_confirmations)) > processor.max_attempts:
            raise HTTPException(400, "min_confirmations cannot exceed max_attempts")
        trimmed = _apply_settings(updates)
        return {"ok": True, "applied": updates, "trimmed": trimmed}

    @app.post("/api/backup/now")
    def backup_now():
        f = cfg["faceid"]
        bdir = _P(f.get("backup_dir") or (data_dir / "backups"))
        try:
            p = write_backup_file(data_dir, bdir)
        except (OSError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        prune_backups(bdir, int(f.get("backup_keep", 7)))
        return {"ok": True, "file": str(p)}

    @app.get("/api/backup")
    def backup():
        """Komplette Galerie (persons + ignored) als tar.gz — die einzige unersetzliche
        Datenquelle. Unknown-Queue und Frigate-Vollbilder werden bewusst ausgelassen."""
        ts = time.strftime("%Y%m%d-%H%M%S")
        return Response(build_backup_gz(data_dir), media_type="application/gzip",
                        headers={"Content-Disposition": f'attachment; filename="faceid-backup-{ts}.tar.gz"'})

    @app.post("/api/restore")
    async def restore(file: UploadFile, merge: bool = False):
        """Backup einspielen. merge=false (Default) ersetzt persons+ignored komplett;
        merge=true fügt nur fehlende Personen/Anker hinzu (bestehende bleiben). 7.6.19: see restore.py."""
        from . import restore as restoring
        profiles = getattr(processor, "camera_profiles", None)
        try:
            result = await run_in_threadpool(restoring.restore, file.file, data_dir=data_dir, gallery=gallery,
                                             profiles=profiles, merge=merge)
        except restoring.Busy as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except Exception as exc:
            log.exception("A restore failed")
            raise HTTPException(500, "השחזור נכשל. הפעילו מחדש את FaceID כדי לחזור למצב הקודם; עד אז אין בקשות פתיחה"
                                if restoring.waiting(Path(data_dir).resolve()) else
                                "השחזור נכשל. הנתונים נשארו כפי שהיו") from exc
        if profiles is not None:
            profiles.on_change()       # 7.6.16: the restored door permissions count now
        return result

    @app.get("/api/logs")
    def logs(limit: int = 300, level: str | None = None):
        """Die letzten Logzeilen — im Container und standalone sonst nur per Terminal
        einsehbar, genau wenn man wissen will warum nichts erkannt wird."""
        buf = logbuffer.buffer()
        if buf is None:
            return {"lines": [], "note": "Log-Puffer nicht aktiv"}
        return {"lines": buf.tail(max(1, min(limit, 500)), level)}

    @app.get("/api/audit")
    def audit(limit: int = 100, status: str | None = None):
        if processor.audit is None:
            return {"events": []}
        return {"events": processor.audit.recent(limit=limit, status=status)}

    @app.get("/api/activity")
    def activity(
        request: Request,
        limit: int = 100, offset: int = 0, status: str | None = None,
        person: str | None = None, camera: str | None = None,
        date_from: float | None = None, date_to: float | None = None,
        q: str | None = None, include_presence_updates: bool = False,
        wall: bool = False, timeline: bool = False,
        before_ts: float | None = None, before_id: str | None = None,
    ):
        if timeline:
            # Half-open local day, allowing the extra hour at a DST transition.
            if (date_from is None or date_to is None or not 0 < date_to - date_from <= 25 * 3600
                    or offset or (before_ts is None) != (before_id is None)
                    or (before_ts is not None and not date_from <= before_ts < date_to)):
                raise HTTPException(400, "Invalid timeline window or cursor")
            wall = True
        if processor.audit is None:
            return {"events": [], "scenarios": []}
        if wall:
            if status not in (None, "recognized", "unknown"):
                raise HTTPException(400, "Invalid wall filter")
            result = processor.audit.search_events(
                wall=True, limit=limit, offset=offset, person=person, camera=camera,
                status=status, date_from=date_from, date_to=date_to,
                passages=bool(person) and status == "recognized" and include_presence_updates,
                timeline=timeline, before_ts=before_ts, before_id=before_id,
            )
            session = getattr(request.state, "faceid_session", {})
            journal = getattr(getattr(processor, "access1", None), "journal", None)
            if timeline and journal and result["events"] and session.get("role") == "admin":
                # Exact event only. Never copy another attempt from the visit,
                # expose the journal, or infer physical access from recognition.
                try:
                    latest = {}
                    for attempt in journal.visit_attempts([r["event_id"] for r in result["events"]]):
                        latest.setdefault(attempt["face_event_id"], attempt)
                    for row in result["events"]:
                        attempt = latest.get(row["event_id"])
                        if not attempt:
                            continue
                        state = attempt["state"]
                        if state in {"blocked", "denied"} and not row["blocked"]:
                            row["blocked"] = "access_denied"
                        if state in {"blocked", "denied", "pending", "dispatched", "accepted", "cancelled",
                                     "expired", "failed", "relay_activated", "completed", "unconfirmed", "expired_unconfirmed"}:
                            row["access_state"] = state
                            if state in {"relay_activated", "completed"}:
                                try:
                                    receipt = json.loads(attempt.get("result") or "null")
                                except (TypeError, ValueError):
                                    receipt = None
                                if (isinstance(receipt, dict) and receipt.get("status") == state
                                        and receipt.get("execution_confirmed") is True
                                        and receipt.get("door_open_confirmed") is True):
                                    row["door_open_confirmed"] = True
                except (OSError, sqlite3.Error):
                    result["access_unavailable"] = True
            if not person or timeline:
                profiles = getattr(processor, "camera_profiles", None)
                result["cameras"] = sorted(set(profiles.all() if profiles else ()) |
                                           set(getattr(processor, "cameras", ()) or ()) |
                                           {row["camera"] for row in result["events"]})
            return result
        result = processor.audit.search_events(
            limit=limit, offset=offset, status=status, person=person,
            camera=camera, date_from=date_from, date_to=date_to, query=q,
            include_presence_updates=include_presence_updates,
        )
        result["scenarios"] = processor.audit.recent_scenarios(limit=limit)
        return result

    @app.get("/api/activity/{event_id}/image")
    async def activity_image(event_id: str, thumbnail: bool = False, original: bool = False,
                             tile: bool = False):
        """Proxy and cache a review image without exposing Frigate credentials. The clearer later
        picture is shown when there is one; `original` is always the picture of the recognition."""
        if processor.audit is None:
            raise HTTPException(404, "Audit is not available")
        exists = getattr(processor.audit, "event_exists", None)
        known = await run_in_threadpool(exists, event_id) if callable(exists) else (
            await run_in_threadpool(processor.audit.event_detail, event_id)) is not None
        if not known:
            raise HTTPException(404, "Unknown event")
        cached = await image_delivery.evidence(processor.audit, processor.frigate, event_id)
        if cached is None or not await run_in_threadpool(cached.is_file):
            raise HTTPException(
                404, "The event image is no longer available in Frigate"
            )
        better = processor.audit.better_picture_path(event_id)
        if not original and await run_in_threadpool(better.is_file):
            cached = better
        headers = {"Cache-Control": "private, no-cache" if is_local_sighting(event_id) else "private, max-age=86400"}
        if thumbnail:
            try:
                content = await run_in_threadpool(image_delivery.thumbnail, cached, tile=tile)
            except (OSError, ValueError):
                raise HTTPException(404, "The event image is no longer available") from None
            return Response(content, media_type="image/jpeg", headers=headers)
        return FileResponse(cached, media_type="image/jpeg", headers=headers)

    def frigate_clip_response(event_id, headers, *, recording_path=None):
        from urllib.parse import quote
        native = is_local_sighting(event_id) or recording_path is not None
        path = recording_path or f"/api/events/{quote(event_id, safe='')}/clip.mp4"
        if native and not recording_path:
            resolver = getattr(processor.audit, "event_metadata", None)
            metadata = (resolver(event_id) if callable(resolver) else
                        (processor.audit.event_detail(event_id) or {}).get("event"))
            path = sighting_recording_path(metadata)
            if path is None:
                raise HTTPException(404, "No recording window is available for this sighting")
        try:
            upstream = processor.frigate.request(
                "GET", path,
                headers=headers, stream=True,
                timeout=(processor.frigate.timeout, processor.frigate.timeout * 8),
            )
            if not native and upstream.status_code == 404 and hasattr(processor.frigate, "event"):
                upstream.close()
                metadata = processor.frigate.event(event_id)
                # Preserve the recording fallback for this exact finished event.
                # An ongoing event has no bounded recording clip yet.
                if metadata and metadata.get("camera") and metadata.get("start_time") and metadata.get("end_time"):
                    start = max(0.0, float(metadata["start_time"]) - 2.0)
                    end = float(metadata["end_time"]) + 2.0
                    if end > start:
                        camera = quote(str(metadata["camera"]), safe="")
                        upstream = processor.frigate.request(
                            "GET", f"/api/{camera}/start/{start:.3f}/end/{end:.3f}/clip.mp4",
                            headers=headers, stream=True,
                            timeout=(processor.frigate.timeout, processor.frigate.timeout * 8),
                        )
        except requests.exceptions.SSLError as exc:
            raise HTTPException(502, "Frigate TLS certificate verification failed") from exc
        except requests.exceptions.Timeout as exc:
            raise HTTPException(504, "Frigate clip preparation timed out; retry after the event has finished") from exc
        except requests.RequestException as exc:
            raise HTTPException(502, "Frigate clip connection failed") from exc
        return upstream

    @app.get("/api/activity/{event_id}/clip/status")
    def activity_clip_status(event_id: str, prepare: bool = False, probe: bool = False):
        if processor.audit is None or processor.audit.event_detail(event_id) is None:
            raise HTTPException(404, "Unknown event")
        if probe:
            if processor.media_store is not None and processor.media_store.cached_clip_path(event_id) is not None:
                return {"cached": True, "ready": True, "retryable": False,
                        "seekable": True,
                        "message": "FaceID has a cached clip. Check browser codec support and the HA ingress connection if playback fails."}
            # Inspect the exact playback endpoint, reading no video body and exposing no credentials.
            upstream = frigate_clip_response(event_id, {"Accept-Encoding": "identity", "Range": "bytes=0-0"})
            code = upstream.status_code
            upstream.close()
            messages = {
                400: "Frigate has no ready recording segments for this event time window (HTTP 400).",
                401: "Frigate rejected the FaceID login for clip access (HTTP 401).",
                403: "The FaceID Frigate account is not allowed to read this camera clip (HTTP 403).",
                404: "Frigate has no playable clip for this event yet, or its recordings have expired (HTTP 404).",
                416: "Frigate rejected the requested video byte range (HTTP 416).",
            }
            ready = code in (200, 206)
            message = ("Frigate supplies the clip. Retry playback; if it still fails, check browser codec support and the HA ingress connection."
                       if ready else messages.get(code, f"Frigate clip request failed (HTTP {code})."))
            detail = processor.audit.event_detail(event_id)["event"]
            end = detail.get("end_ts")
            recent = detail.get("status") == "processing" or (isinstance(end, (int, float)) and 0 <= time.time() - end < 90)
            return {"upstream_http": code, "ready": ready, "message": message,
                    "seekable": code == 206,
                    "retryable": code in (400, 404) and recent}
        if processor.media_store is None:
            return {"cached": False, "has_clip": None, "legacy_stream": True}
        status = processor.media_store.status(event_id)
        if prepare and not status["cached"]:
            path = processor.media_store.clip_path(event_id)
            status["cached"] = path is not None
            status["ready"] = path is not None
            if path is None:
                raise HTTPException(
                    404,
                    "Frigate has no event clip and no recording could be built for this time window",
                )
        else:
            status["ready"] = status["cached"]
        return status

    @app.get("/api/activity/{event_id}/clip")
    def activity_clip(event_id: str, request: Request, download: bool = False, seekable: bool = False):
        """Serve cached bytes immediately, otherwise proxy Frigate's byte stream."""
        exists = getattr(processor.audit, "event_exists", None)
        known = (exists(event_id) if callable(exists) else
                 processor.audit is not None and processor.audit.event_detail(event_id) is not None)
        if not known:
            raise HTTPException(404, "Unknown event")
        response_headers = {"Cache-Control": "private, no-cache" if is_local_sighting(event_id) else "private, max-age=300"}
        disposition = "attachment" if download else "inline"
        safe_event_id = "".join(char for char in event_id if char.isalnum() or char in "-_")[:80] or "event"
        response_headers["Content-Disposition"] = f'{disposition}; filename="faceid-{safe_event_id}.mp4"'
        if processor.media_store is not None:
            path = processor.media_store.cached_clip_path(event_id)
            # Only a failed player asks for compatibility preparation. Preserve
            # immediate progressive playback (including large clips) by default.
            if path is None and seekable:
                path = processor.media_store.clip_path(event_id)
                if path is None:
                    raise HTTPException(502, "Could not prepare a seekable recording within the cache limits; retry original playback")
            if path is not None:
                return FileResponse(path, media_type="video/mp4", headers=response_headers)

        return stream_clip(request, event_id, response_headers)

    def stream_clip(request, event_id, response_headers, *, recording_path=None):
        from starlette.background import BackgroundTask
        headers = {"Accept-Encoding": "identity"}
        for name in ("Range", "If-Range"):
            if request.headers.get(name):
                headers[name] = request.headers[name]
        upstream = frigate_clip_response(event_id, headers, recording_path=recording_path)
        if upstream.status_code == 416:
            content_range = upstream.headers.get("content-range")
            upstream.close()
            return Response(status_code=416, headers={"Content-Range": content_range} if content_range else {})
        if upstream.status_code not in (200, 206):
            status = upstream.status_code
            upstream.close()
            if status in (401, 403):
                raise HTTPException(502, f"Frigate denied clip access (HTTP {status}); check the FaceID Frigate account and camera permissions")
            if status >= 500:
                raise HTTPException(502, f"Frigate could not prepare the clip (HTTP {status}); check Frigate logs")
            if status == 400:
                raise HTTPException(409, "Frigate has no ready recording segments for this event time window (HTTP 400); retry after recording finishes")
            if status == 404:
                raise HTTPException(404, "The clip is not available yet, or the recording has expired in Frigate (HTTP 404).")
            raise HTTPException(502, f"Unexpected Frigate clip response (HTTP {status})")

        def chunks():
            try:
                yield from upstream.iter_content(chunk_size=1 << 16)
            finally:
                upstream.close()

        for name in ("content-range", "accept-ranges", "content-length", "etag", "last-modified"):
            if upstream.headers.get(name):
                response_headers[name.title()] = upstream.headers[name]
        return StreamingResponse(
            chunks(), status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "video/mp4"),
            headers=response_headers,
            background=BackgroundTask(upstream.close),
        )

    register_entry_review(app, processor, stream_clip)

    @app.get("/api/activity/{event_id}/references")
    def activity_references(event_id: str):
        if processor.audit is None:
            raise HTTPException(404, "Audit is not available")
        detail = processor.audit.event_detail(event_id)
        if detail is None:
            raise HTTPException(404, "Unknown event")
        event = detail["event"]
        name = event.get("person") or event.get("probable_person")
        matches = []
        for slug, person in gallery.persons().items():
            if person["name"] == name:
                matches = [
                    {"url": f"media/persons/{slug}/{filename}",
                     "caption": f"דוגמת ייחוס של {name}"}
                    for filename in (person.get("files") or [])[:3]
                ]
                break
        return {"person": name, "references": matches,
                "note": "Reference examples, not additional event frames."}

    @app.get("/api/persons/{slug}/profile")
    def person_profile(
        slug: str, timezone: str | None = None,
        timezone_offset: int | None = None,
    ):
        person = gallery.persons().get(slug)
        if person is None:
            raise HTTPException(404, "Unknown person")
        profile = (
            processor.audit.person_profile(
                person["name"], timezone_name=timezone,
                timezone_offset_minutes=timezone_offset,
            )
            if processor.audit else {"person": person["name"], "events": []}
        )
        profile["gallery"] = {
            "photos": len(person.get("files") or []),
            "images": [f"media/persons/{slug}/{file}" for file in (person.get("files") or [])],
            "sources": person.get("sources") or {},
            "recommendation": (
                "הוסף עוד תמונות מזוויות ומצלמות שונות"
                if len(person.get("files") or []) < 5 else
                "יש מספיק תמונות בסיס; בדוק את האירועים החלשים"
            ),
        }
        return profile

    @app.get("/api/system-report")
    def system_report():
        report = processor.audit.system_report() if processor.audit else {
            "window_days": 7, "cameras": []
        }
        report["frigate"] = processor.frigate.connection_status()
        report["mqtt"] = (
            processor.mqtt_health() if hasattr(processor, "mqtt_health")
            else {"connected": None}
        )
        report["advanced"] = {
            "runtime": (processor.runtime_health.report()
                        if getattr(processor, "runtime_health", None) else None),
            "frames": (processor.frame_distributor.report()
                       if getattr(processor, "frame_distributor", None) else None),
            "body": (processor.body_recognition.status()
                     if getattr(processor, "body_recognition", None) else None),
            "vision": (processor.vision_advisor.status()
                       if getattr(processor, "vision_advisor", None) else None),
        }
        return report

    @app.get("/api/frigate-sync")
    def frigate_sync_report():
        service = getattr(processor, "frigate_sync", None)
        if service is None:
            raise HTTPException(503, "Frigate gallery sync is not available")
        try:
            return service.report()
        except Exception as exc:
            raise HTTPException(502, f"Could not read Frigate's face library: {exc}") from exc

    @app.get("/api/frigate-sync/image")
    def frigate_sync_image(person: str, file: str):
        service = getattr(processor, "frigate_sync", None)
        if service is None:
            raise HTTPException(503, "Frigate gallery sync is not available")
        try:
            raw = service.remote_image(person, file)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(404, str(exc)) from exc
        return Response(raw, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})

    @app.post("/api/frigate-sync/import")
    def frigate_sync_import(body: dict):
        service = getattr(processor, "frigate_sync", None)
        if service is None:
            raise HTTPException(503, "Frigate gallery sync is not available")
        return service.import_selected(list(body.get("items") or []))

    @app.post("/api/frigate-sync/export")
    def frigate_sync_export(body: dict):
        service = getattr(processor, "frigate_sync", None)
        if service is None:
            raise HTTPException(503, "Frigate gallery sync is not available")
        return service.export_selected(list(body.get("items") or []))

    @app.post("/api/frigate-sync/dismiss")
    def frigate_sync_dismiss(body: dict):
        service = getattr(processor, "frigate_sync", None)
        if service is None:
            raise HTTPException(503, "Frigate gallery sync is not available")
        try:
            return service.dismiss(str(body.get("direction") or ""), list(body.get("items") or []))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/body")
    def body_materials():
        service = getattr(processor, "body_recognition", None)
        if service is None:
            raise HTTPException(503, "Body recognition is not available")
        return service.materials()

    @app.get("/api/body/material/{sample_id}/image")
    def body_material_image(sample_id: str):
        service = getattr(processor, "body_recognition", None)
        if service is None or not sample_id.isalnum():
            raise HTTPException(404, "Unknown material")
        path = service.pending / f"{sample_id}.jpg"
        if not path.is_file():
            raise HTTPException(404, "Unknown material")
        return FileResponse(path, media_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=300"})

    @app.post("/api/body/material/{sample_id}/review")
    def body_material_review(sample_id: str, body: dict):
        service = getattr(processor, "body_recognition", None)
        action, person = str(body.get("action") or ""), body.get("person")
        known = {row["name"] for row in gallery.persons().values()}
        if action == "approve" and person not in known:
            raise HTTPException(400, "Choose an existing person")
        if service is None or not service.review(sample_id, action, person):
            raise HTTPException(404, "Material was not found or the action is invalid")
        return {"ok": True}

    @app.post("/api/body/train")
    def body_train():
        service = getattr(processor, "body_recognition", None)
        if service is None:
            raise HTTPException(503, "Body recognition is not available")
        try:
            return service.train()
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/body/from-event/{event_id}")
    def body_from_event(event_id: str, body: dict):
        service = getattr(processor, "body_recognition", None)
        detail = processor.audit.event_detail(event_id) if processor.audit else None
        person = str(body.get("person") or "")
        if service is None or detail is None:
            raise HTTPException(404, "Event or body service is not available")
        if person not in {row["name"] for row in gallery.persons().values()}:
            raise HTTPException(400, "Choose an existing person")
        image = processor.frigate.snapshot(event_id, crop=True)
        if image is None:
            raise HTTPException(404, "Frigate no longer has this event snapshot")
        result = service.add_pending(event_id, image, person,
                                     detail["event"].get("camera") or "", "human-selected")
        if not result.get("added"):
            raise HTTPException(409, "The image is too small, dark or blurred for body learning")
        return result

    @app.post("/api/body/enabled")
    def body_enabled(body: dict):
        service = getattr(processor, "body_recognition", None)
        if service is None:
            raise HTTPException(503, "Body recognition is not available")
        requested = bool(body.get("enabled"))
        if requested and not service.status()["armed"]:
            raise HTTPException(409, "Review material and train the body model before enabling it")
        service.enabled = requested
        cfg["faceid"]["body_enabled"] = requested
        overlay = {}
        if settings_file.exists():
            try: overlay = json.loads(settings_file.read_text())
            except (json.JSONDecodeError, OSError): pass
        overlay["body_enabled"] = requested
        _atomic_write_json(settings_file, overlay, indent=1)
        return service.status()

    @app.post("/api/recognition-test/{event_id}")
    def recognition_test(event_id: str):
        if processor.audit is None:
            raise HTTPException(404, "Audit is not available")
        detail = processor.audit.event_detail(event_id)
        if detail is None:
            raise HTTPException(404, "Unknown event")
        image = processor.frigate.snapshot(event_id, crop=True)
        if image is None:
            cached = processor.audit.evidence_path(event_id)
            image = cv2.imread(str(cached)) if cached.is_file() else None
        event = detail["event"]
        body_result = ({"status": "no-image", "advisory": True} if image is None else
                       processor.body_recognition.predict(image, event_id)
                       if getattr(processor, "body_recognition", None) else {"enabled": False})
        candidates = [name for name in (event.get("person"), body_result.get("candidate")) if name]
        vision = (processor.vision_advisor.inspect(event_id, list(dict.fromkeys(candidates)))
                  if getattr(processor, "vision_advisor", None) else {"enabled": False})
        return {"event_id": event_id,
                "face": {"decision": event.get("status"), "person": event.get("person"),
                         "score": event.get("score"), "margin": event.get("margin"),
                         "authority": "identity"},
                "body": body_result, "vision": vision,
                "policy": "Only the face result or an explicit human review establishes identity."}

    @app.get("/api/recognition-test/{event_id}/grid")
    def recognition_test_grid(event_id: str):
        service = getattr(processor, "vision_advisor", None)
        if service is None:
            raise HTTPException(404, "Vision advisor is not available")
        path = service.candidate_grid(event_id)
        if path is None:
            raise HTTPException(404, "No event frames are available")
        return FileResponse(path, media_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=300"})

    @app.get("/api/gallery-coach")
    def gallery_coach():
        report = gallery_coach_report(gallery)
        connector = getattr(processor, "access1", None)
        return add_door_coverage(report, gallery, getattr(connector, "door_names", ()) or ())

    @app.post("/api/gallery-coach/set-aside")
    def gallery_coach_set_aside(body: dict):
        slug, file = str(body.get("slug") or ""), str(body.get("file") or "")
        try:
            moved = gallery.set_aside_face(slug, file, str(body.get("reason") or ""))
        except OSError as exc:
            log.exception("A photo could not be set aside")
            raise HTTPException(503, "לא ניתן להעביר את התמונה הצידה כרגע. היא נשארה בשימוש") from exc
        if not moved:
            raise HTTPException(404, "Reference image was not found")
        return {"ok": True, "slug": slug, "file": file}

    @app.get("/api/daily-summary")
    def daily_summary():
        rows = (
            processor.audit.search_events(
                limit=500, date_from=time.time() - 86400
            )["events"] if processor.audit else []
        )
        recognized = [row for row in rows if row["status"] == "recognized"]
        people_seen = sorted({
            row["person"] for row in recognized if row.get("person")
        })
        return {
            "events": len(rows), "recognized": len(recognized),
            "needs_review": sum(
                row["status"] in ("unknown", "ambiguous") for row in rows
            ),
            "people": people_seen,
            "summary": (
                f"ב־24 השעות האחרונות היו {len(rows)} אירועים, "
                f"{len(recognized)} זיהויים ו־"
                f"{sum(row['status'] in ('unknown', 'ambiguous') for row in rows)} "
                "אירועים שממתינים לבדיקה."
            ),
            "identity_policy": "AI never decides a person's identity.",
        }

    @app.get("/api/privacy")
    def privacy():
        images = [*list((data_dir / "audit_images").glob("*.jpg")),
                  *list((data_dir / "face_search_images").glob("*.jpg"))]
        return {
            "audit_events": (
                processor.audit.search_events(limit=1)["total"]
                if processor.audit else 0
            ),
            "evidence_images": len(images),
            "evidence_bytes": sum(
                image.stat().st_size for image in images if image.is_file()
            ),
            "known_evidence_days": int(
                cfg["faceid"].get("known_evidence_days", 30)
            ),
            "unknown_evidence_days": int(
                cfg["faceid"].get("unknown_evidence_days", 14)
            ),
            "identity_policy": (
                "AI descriptions and search never choose or change identity."
            ),
        }

    @app.get("/api/access-policy")
    def access_policy():
        service = getattr(processor, "access_control", None)
        return service.policy() if service else {"enabled": False, "roles": {}}

    class PrivacyBody(BaseModel):
        known_days: int = 30
        unknown_days: int = 14

    @app.post("/api/privacy/prune")
    def privacy_prune(body: PrivacyBody):
        if processor.audit is None:
            raise HTTPException(404, "Audit is not available")
        known = max(1, min(int(body.known_days), 3650))
        unknown = max(1, min(int(body.unknown_days), 3650))
        removed = processor.audit.prune_evidence(known, unknown)
        return {"ok": True, "removed_images": removed}

    @app.get("/api/dashboard")
    def dashboard(
        q: str | None = None, person: str | None = None,
        status: str | None = None, watchlist: str | None = None,
        camera: str | None = None, offset: int = 0, limit: int = 60,
    ):
        selected_person = person
        people = gallery.persons()
        stats = processor.audit.person_statistics() if processor.audit else {}
        visits = getattr(processor, "visits", None)
        bulk_visits = getattr(visits, "person_statistics_many", None)
        visit_statistics = bulk_visits([person["name"] for person in people.values()]) if bulk_visits else {}
        cards = []
        for slug, person in people.items():
            person_stats = stats.get(person["name"], {})
            files = person.get("files") or []
            visit_stats = (
                visit_statistics.get(person["name"], {}) if bulk_visits
                else visits.person_statistics(person["name"]) if visits else {}
            )
            cards.append({
                "slug": slug,
                "name": person["name"],
                "photo": f"media/persons/{slug}/{files[0]}" if files else None,
                "reference_photos": int(person.get("count", len(files))),
                "favorite": bool(person.get("favorite")),
                "watchlist": person.get("watchlist", "normal"),
                "notify_on_recognition": bool(person.get("notify_on_recognition")),
                "appearances": int(person_stats.get("appearances", 0)),
                "today": int(person_stats.get("today", 0)),
                "last_7_days": int(person_stats.get("last_7_days", 0)),
                "last_30_days": int(person_stats.get("last_30_days", 0)),
                "avg_score": float(person_stats.get("avg_score", 0)),
                "last_seen": person_stats.get("last_seen"),
                "last_camera": person_stats.get("last_camera"),
                "last_score": float(person_stats.get("last_score", 0)),
                "top_camera": person_stats.get("top_camera"),
                "cameras": person_stats.get("cameras", []),
                "visit_statistics": visit_stats,
            })
        cards.sort(key=lambda item: (
            not item["favorite"], -(item["last_seen"] or 0), item["name"].casefold()
        ))
        identity_names = None
        if watchlist:
            if watchlist not in {"black", "white", "normal"}:
                raise HTTPException(400, "Invalid watchlist")
            identity_names = [p["name"] for p in people.values()
                              if p.get("watchlist", "normal") == watchlist]
        recent = processor.audit.search_events(
            limit=limit, offset=offset, status=status, person=selected_person,
            camera=camera, query=q, confirmed_identity=True,
            identity_names=identity_names,
        ) if processor.audit else {"events": [], "total": 0, "cameras": []}
        return {
            "summary": (
                processor.audit.dashboard_summary() if processor.audit else {}
            ),
            "people": cards,
            "recent": recent["events"],
            "recent_total": recent["total"],
            "cameras": recent["cameras"],
        }

    class CameraProfileBody(BaseModel):
        observation_source: str | None = None
        trust_local_video_network: bool | None = None
        direct_rtsp_url: str | None = None
        clear_direct_rtsp: bool = False
        min_face_px: int
        enabled: bool | None = None
        role: str = "observation"
        mode: str = "standard"
        night_min_face_px: int | None = None
        burst_frames: int = 8
        high_resolution: bool = False
        fast_recognition: bool | None = None
        recognition_mode: str | None = None
        recognition_interval_seconds: float | None = None
        recognition_rearm_seconds: float | None = None
        critical: bool | None = None
        require_second_factor: bool = True
        liveness_mode: str | None = None
        roi: list[float] | None = None

    class CameraRoleBody(BaseModel):
        model_config = ConfigDict(extra="forbid")
        role: str

    def _camera_names():
        names = set(getattr(processor, "cameras", set()) or set())
        profiles = getattr(processor, "camera_profiles", None)
        if profiles:
            names.update(profiles.all().keys())
        if processor.audit:
            names.update(item["camera"] for item in processor.audit.system_report()["cameras"])
        names.update(processor.frigate.cameras())
        return sorted(name for name in names if name)

    @app.get("/api/guests")
    def guests():
        service = getattr(processor, "guest_access", None)
        if service is None:
            raise HTTPException(503, "Guest access is unavailable")
        return {
            "guests": service.list(), "history": service.history(50),
            "threshold": service.threshold, "margin": service.margin,
            "safety": "A face match creates eligibility only. Liveness and a second factor are required before entry is authorized.",
        }

    @app.post("/api/guests")
    async def create_guest(name: str, valid_from: float, valid_until: float,
                           max_entries: int = 1, cameras: str = "", file: UploadFile = None):
        service = getattr(processor, "guest_access", None)
        if service is None:
            raise HTTPException(503, "Guest access is unavailable")
        if file is None:
            raise HTTPException(400, "A clear guest photo is required")
        raw = await file.read()
        if len(raw) > 15_000_000:
            raise HTTPException(413, "Photo is larger than 15 MB")
        image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise HTTPException(400, "The uploaded file is not a readable image")
        if max(image.shape[:2]) > 2400:
            scale = 2400 / max(image.shape[:2]); image = cv2.resize(image, None, fx=scale, fy=scale)
        face, image = find_face_padded(engine, image, min_px=100)
        if face is None:
            raise HTTPException(400, "No clear face of at least 100 pixels was found")
        quality = measure_face_quality(image, face, min_face_px=100, min_quality=max(.4, processor.min_face_quality))
        if not quality.usable:
            raise HTTPException(400, "The face is not sharp, bright or frontal enough for temporary access")
        selected = [item for item in cameras.split(",") if item]
        unknown = set(selected) - set(_camera_names())
        if unknown:
            raise HTTPException(400, f"Unknown cameras: {', '.join(sorted(unknown))}")
        try:
            guest = service.create(
                name=name, valid_from=valid_from, valid_until=valid_until,
                max_entries=max_entries, allowed_cameras=selected,
                crop=crop_face(image, face.bbox), embedding=face.normed_embedding,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "guest": guest, "quality": quality.to_dict()}

    @app.post("/api/guests/{guest_id}/revoke")
    def revoke_guest(guest_id: str):
        try:
            return {"ok": True, "guest": processor.guest_access.revoke(guest_id)}
        except KeyError as exc:
            raise HTTPException(404, "Unknown guest") from exc

    @app.delete("/api/guests/{guest_id}")
    def delete_guest(guest_id: str):
        try:
            processor.guest_access.delete(guest_id)
        except KeyError as exc:
            raise HTTPException(404, "Unknown guest") from exc
        return {"ok": True}

    @app.post("/api/guests/{guest_id}/authorize")
    def authorize_guest(guest_id: str, body: dict):
        event_id = str(body.get("event_id") or "")
        detail = processor.audit.event_detail(event_id) if processor.audit and event_id else None
        pending = next((item for item in processor.guest_access.history(1000)
                        if item.get("guest_id") == guest_id and item.get("event_id") == event_id), None)
        guest = next((item for item in processor.guest_access.list() if item["id"] == guest_id), None)
        if not detail or not pending or not guest:
            raise HTTPException(400, "No matching server-verified guest recognition was found")
        event = detail["event"]
        if event.get("status") != "recognized" or event.get("person") != guest["name"]:
            raise HTTPException(400, "The event is not a finalized recognition for this guest")
        try:
            return processor.guest_access.evaluate(
                guest_id, camera=str(event.get("camera") or ""),
                score=float(event.get("score") or 0),
                runner_up_score=max(0.0, float(event.get("score") or 0) - float(event.get("margin") or 0)),
                liveness_confirmed=event.get("liveness_status") == "live",
                second_factor=bool(body.get("second_factor")),
                event_id=event_id,
            )
        except KeyError as exc:
            raise HTTPException(404, "Unknown guest") from exc

    @app.get("/api/site-map")
    def site_map(days: int = 7):
        service = getattr(processor, "site_intelligence", None)
        if service is None:
            raise HTTPException(503, "Site intelligence is unavailable")
        cameras = _camera_names()
        visits = processor.visits.list(days=max(1, min(days, 30)), limit=50)
        latest = {}
        for visit in visits:
            latest.setdefault(visit["person"], visit)
        return {
            "map": service.map(cameras),
            "analytics": service.analytics(cameras=cameras, days=days),
            "people": [{
                "person": item["person"], "camera": item["last_camera"],
                "last_seen": item["end_ts"], "open": item["open"],
                "route": item["route"], "timeline": item.get("timeline", []),
            } for item in latest.values()],
        }

    @app.post("/api/site-map")
    def save_site_map(body: dict):
        service = getattr(processor, "site_intelligence", None)
        if service is None:
            raise HTTPException(503, "Site intelligence is unavailable")
        try:
            updated = service.update(body, _camera_names())
            graph = {camera: set() for camera in _camera_names()}
            for left, right in updated.get("links", []):
                graph.setdefault(left, set()).add(right)
                graph.setdefault(right, set()).add(left)
            if getattr(processor, "scenario_manager", None) is not None:
                processor.scenario_manager.camera_graph = graph
            if getattr(processor, "reid", None) is not None:
                processor.reid.camera_graph = graph
            return {"ok": True, "map": updated}
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/cameras/studio")
    def camera_studio(request: Request, days: int = 7):
        profiles = getattr(processor, "camera_profiles", None)
        session = getattr(request.state, "faceid_session", {})
        if session.get("enforced") and session.get("role") == "viewer":
            cameras = [{"camera":camera, "liveness_mode":profiles.get(camera)["liveness_mode"] if profiles else "advisory"}
                       for camera in _camera_names()]
            return {"window_days":max(1, min(days, 90)), "cameras":cameras}
        funnels = {
            row["camera"]: row for row in (
                processor.audit.camera_funnels(days) if processor.audit else []
            )
        }
        cameras = []
        for camera in _camera_names():
            profile = profiles.get(camera) if profiles else {
                "camera": camera, "min_face_px": processor.min_face_px,
                "role": "observation",
            }
            profile["enabled"] = processor.camera_enabled(camera)
            samples = (
                processor.audit.camera_samples(camera, 24) if processor.audit else []
            )
            threshold = profile["min_face_px"]
            measurable = [row for row in samples if int(row.get("face_px") or 0) > 0]
            accepted = sum(int(row["face_px"]) >= threshold for row in measurable)
            cameras.append({
                **profile, "funnel": funnels.get(camera, {}), "samples": samples,
                "impact": {
                    "measured": len(measurable), "accepted": accepted,
                    "rejected": len(measurable) - accepted,
                },
            })
        return {"window_days": max(1, min(days, 90)), "cameras": cameras}

    from fastapi.exceptions import RequestValidationError
    from fastapi.exception_handlers import request_validation_exception_handler
    @app.exception_handler(RequestValidationError)
    async def private_profile_validation(request, exc):
        if request.url.path.startswith('/api/cameras/') and request.url.path.endswith('/profile'):
            recognition_capture_emit(processor, None, request.path_params.get('camera'),
                                     'profile_save_failed', http_status=422, reason='invalid_camera_settings')
            return JSONResponse(status_code=422,content={'detail':'Invalid camera settings'})
        return await request_validation_exception_handler(request,exc)

    @app.post("/api/cameras/{camera}/profile")
    async def save_camera_profile(camera: str, body: CameraProfileBody | CameraRoleBody, request: Request):
        role_only = isinstance(body, CameraRoleBody)
        requested_source = None if role_only else body.observation_source
        requested_trust = None if role_only else body.trust_local_video_network
        recognition_capture_emit(processor, None, camera, 'profile_save_requested',
            requested_source=requested_source, requested_trust=requested_trust)
        profiles = getattr(processor, "camera_profiles", None)
        if profiles is None:
            recognition_capture_emit(processor, None, camera, 'profile_save_failed',
                                     http_status=503, reason='profiles_unavailable')
            raise HTTPException(503, "Camera profiles are unavailable")
        try:
            existing = None if role_only else profiles.get(camera)
        except Exception:
            recognition_capture_emit(processor, None, camera, 'profile_save_failed',
                                     http_status=500, reason='profile_read_failed')
            raise
        if (role_only
                or (requested_source is not None and requested_source != existing.get('observation_source','snapshots'))
                or (requested_trust is not None and requested_trust != existing.get('trust_local_video_network',False))
                or body.direct_rtsp_url is not None or body.clear_direct_rtsp):
            from .access1_admin import require_pairing_admin, require_setup_admin
            try:
                require_admin = require_setup_admin if role_only else require_pairing_admin
                await require_admin(request)
            except HTTPException as exc:
                recognition_capture_emit(processor, None, camera, 'profile_save_failed',
                                         http_status=exc.status_code, reason='profile_admin_required')
                raise
        try:
            if role_only:
                try:
                    profile = profiles.set_role(camera, body.role)
                except OSError:
                    recognition_capture_emit(processor, None, camera, 'profile_save_failed',
                                             http_status=503, reason='profile_persistence_failed')
                    raise HTTPException(503, "Camera profiles are unavailable") from None
            else:
                profile = profiles.update(
                    camera, min_face_px=body.min_face_px, role=body.role,
                    observation_source=requested_source,
                    trust_local_video_network=requested_trust,
                    direct_rtsp_url=body.direct_rtsp_url, clear_direct_rtsp=body.clear_direct_rtsp,
                    mode=body.mode, night_min_face_px=body.night_min_face_px,
                    burst_frames=body.burst_frames,
                    high_resolution=body.high_resolution,
                    fast_recognition=body.fast_recognition,
                    recognition_mode=body.recognition_mode,
                    recognition_interval_seconds=body.recognition_interval_seconds,
                    recognition_rearm_seconds=body.recognition_rearm_seconds,
                    critical=body.critical,
                    require_second_factor=body.require_second_factor,
                    liveness_mode=body.liveness_mode,
                    roi=body.roi,
                    enabled=body.enabled,
                )
        except ValueError as exc:
            recognition_capture_emit(processor, None, camera, 'profile_save_failed',
                                     http_status=400, reason='profile_validation_failed')
            raise HTTPException(400, str(exc)) from exc
        except Exception:
            recognition_capture_emit(processor, None, camera, 'profile_save_failed',
                                     http_status=500, reason='profile_persistence_failed')
            raise
        if recognition_capture_active(processor, camera):
            # Passive readback is isolated: failed diagnostics must not turn an
            # otherwise successful save into a new error or retry the mutation.
            try:
                safe = profile_capture_fields(profile)
                persisted = profiles.get(camera)
                persisted_safe = profile_capture_fields(persisted)
                status = profiles.read_status() if hasattr(profiles, 'read_status') else {}
                recognition_capture_emit(processor, None, camera, 'profile_save_result', http_status=200,
                    saved_source=safe['source'], saved_trust=safe['trust'],
                    requested_source=requested_source, requested_trust=requested_trust,
                    persisted_source=persisted_safe['source'], persisted_trust=persisted_safe['trust'],
                    source_matches_request=requested_source is None or persisted_safe['source'] == requested_source,
                    trust_matches_request=requested_trust is None or persisted_safe['trust'] == requested_trust,
                    profile_read_status=status.get('status', 'unknown'), profile_fallback_used=status.get('fallback_used', False),
                    profile_revision=persisted_safe['profile_revision'])
            except Exception:
                recognition_capture_emit(processor, None, camera, 'profile_save_result', http_status=200,
                                         reason='profile_readback_unavailable')
        return {"ok": True, "profile": profile}

    class CameraEnabledBody(BaseModel):
        enabled: bool

    @app.post("/api/cameras/{camera}/enabled")
    def set_camera_enabled(camera: str, body: CameraEnabledBody):
        if camera not in _camera_names():
            raise HTTPException(404, "Unknown camera")
        try:
            profile = processor.set_camera_enabled(camera, body.enabled)
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(503, str(exc)) from exc
        profile["enabled"] = processor.camera_enabled(camera)
        return {
            "ok": True,
            "camera": camera,
            "enabled": profile["enabled"],
            "profile": profile,
        }

    @app.get("/api/cameras/{camera}/frame")
    def camera_frame(camera: str):
        if camera not in _camera_names():
            raise HTTPException(404, "Unknown camera")
        try:
            content = camera_calibration.frame(camera)
        except CalibrationUnavailable as exc:
            raise HTTPException(404 if str(exc) == 'snapshot_unavailable' else 503, str(exc), headers={"Cache-Control":"no-store", "Retry-After":"2"}) from None
        return Response(
            content=content, media_type="image/jpeg",
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @app.get("/api/cameras/{camera}/analyze")
    def analyze_camera_frame(camera: str, include_preview: bool = False):
        if camera not in _camera_names():
            raise HTTPException(404, "Unknown camera")
        try:
            result = camera_calibration.analyze(camera, include_preview)
        except CalibrationUnavailable as exc:
            raise HTTPException(404 if str(exc) == 'snapshot_unavailable' else 503, str(exc), headers={"Cache-Control":"no-store", "Retry-After":"2"}) from None
        return JSONResponse(result, headers={"Cache-Control":"no-store, max-age=0"})

    @app.get("/api/intercom")
    def intercom_overview():
        profiles = getattr(processor, "camera_profiles", None)
        rows = []
        for camera in _camera_names():
            profile = profiles.get(camera) if profiles else {}
            if profile.get("mode") == "intercom" or profile.get("role") == "intercom":
                rows.append(profile)
        return {
            "cameras": rows,
            "policy": "Face recognition alone never authorizes an unlock.",
            "recommended": {
                "reference_photos": "5-10 diverse clear photos",
                "face_size": "Use the visual test; 120px or more is a strong starting point",
                "second_factor": True,
            },
        }

    @app.get("/api/liveness")
    def liveness_overview():
        service = getattr(processor, "liveness", None)
        profiles = getattr(processor, "camera_profiles", None)
        blocked = []
        if processor.audit:
            blocked.extend(processor.audit.search_events(
                status="spoof_suspected", limit=50,
            )["events"])
            blocked.extend(processor.audit.search_events(
                status="liveness_unconfirmed", limit=50,
            )["events"])
            blocked.sort(
                key=lambda row: row.get("start_ts") or row.get("updated_ts") or 0,
                reverse=True,
            )
            blocked = blocked[:50]
        return {
            "status": service.status() if service else {
                "enabled": False, "model_available": False,
            },
            "cameras": [profiles.get(camera) for camera in _camera_names()] if profiles else [],
            "blocked": blocked,
            "policy": "Required liveness blocks identity; RGB PAD is not a depth/IR guarantee.",
        }

    @app.get("/api/intercom/{camera}/capture/preview")
    def intercom_capture_preview(camera: str):
        """Return only the most recent test frame, held briefly in memory."""
        if camera not in _camera_names():
            raise HTTPException(404, "Unknown camera")
        with capture_preview_lock:
            saved = capture_previews.get(camera)
        if not saved or time.time() - saved[0] > 120:
            raise HTTPException(404, "No recent camera test image")
        return Response(
            content=saved[1], media_type="image/jpeg",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/api/intercom/{camera}/capture")
    def test_intercom_capture(camera: str):
        if camera not in _camera_names():
            raise HTTPException(404, "Unknown camera")
        profile = processor.camera_profiles.get(camera)
        left, top, right, bottom = profile.get("roi", [0, 0, 1, 1])
        candidates, frame_count, w, h = [], 0, 0, 0
        captured_frames = {}
        liveness_history = []
        for index in range(min(int(profile.get("burst_frames", 3)), 8)):
            if index:
                time.sleep(0.08)
            content = processor.frigate.latest_frame_bytes(camera)
            image = cv2.imdecode(np.frombuffer(content or b"", np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                continue
            frame_count += 1
            h, w = image.shape[:2]
            captured_frames[index] = image.copy()
            for face in engine.faces(image):
                cx = float(face.bbox[0] + face.bbox[2]) / 2 / max(w, 1)
                cy = float(face.bbox[1] + face.bbox[3]) / 2 / max(h, 1)
                if not (left <= cx <= right and top <= cy <= bottom):
                    continue
                quality = measure_face_quality(
                    image, face, min_face_px=profile["min_face_px"],
                    min_quality=processor.min_face_quality,
                )
                matches = gallery.match_candidates(face.normed_embedding, limit=2)
                best_match = matches[0] if matches else (None, None, 0.0)
                runner_score = matches[1][2] if len(matches) > 1 else 0.0
                liveness = (
                    processor.liveness.analyze(image, face)
                    if getattr(processor, "liveness", None) else
                    {"state": "unavailable", "live": None, "score": None}
                )
                liveness_history.append(liveness)
                candidates.append({
                    "frame": index,
                    "box": [round(float(value), 1) for value in face.bbox],
                    "person": best_match[1], "match_score": best_match[2],
                    "match_margin": best_match[2] - runner_score,
                    "liveness": liveness,
                    **quality.to_dict(),
                })
        if not frame_count:
            raise HTTPException(404, "Frigate did not return a high-resolution frame")
        best = max(candidates, key=lambda row: row["score"], default=None)
        if not best:
            state, message = "no_face", "לא נמצאו פנים באזור האינטרקום"
        elif not best["usable"]:
            state, message = "improve", "נמצאו פנים, אך כדאי לשפר מרחק, תאורה או חדות"
        elif best["face_px"] < 120:
            state, message = "acceptable", "הצילום מתאים, אך התקרבות נוספת תשפר אמינות"
        else:
            state, message = "excellent", "התמונה מתאימה מאוד לזיהוי באינטרקום"
        liveness_result = (
            processor.liveness.consensus(liveness_history)
            if getattr(processor, "liveness", None) else
            {"state": "unavailable", "confirmed": False}
        )
        if profile.get("liveness_mode") == "required" and not liveness_result.get("confirmed"):
            state = "spoof" if liveness_result.get("state") == "spoof" else "liveness_pending"
            message = (
                "הצילום נראה כמו תמונה או מסך; הזיהוי נחסם"
                if state == "spoof" else
                "עדיין אין מספיק הוכחות חיוּת; הזיהוי לא יאושר לכניסה"
            )
        guidance = []
        if not best:
            guidance.append("מקמו פנים מלאות בתוך התמונה והביטו למצלמה")
        else:
            if best["face_px"] < profile["min_face_px"]:
                guidance.append(
                    f"התקרבו למצלמה: נמדדו {best['face_px']}px ונדרשים לפחות "
                    f"{profile['min_face_px']}px"
                )
            if best["sharpness"] < 0.45:
                guidance.append("החזיקו את הראש יציב ונקו את עדשת המצלמה")
            if best["illumination"] < 0.45:
                guidance.append("הוסיפו אור מול הפנים, לא מאחוריהן")
            if best["contrast"] < 0.30:
                guidance.append("שפרו את התאורה כדי להפריד את הפנים מהרקע")
            if best["frontal"] < 0.65:
                guidance.append("הביטו ישר למצלמה והימנעו מהטיית הראש")
            if best["detection"] < 0.70:
                guidance.append("ודאו שהפנים גלויות ואינן מוסתרות")
        if liveness_result.get("state") == "spoof":
            guidance.insert(0, "הסירו תמונה או מסך מהמצלמה ונסו עם אדם אמיתי")
        elif liveness_result.get("confirmed") and not guidance:
            guidance.append("התמונה ברורה ובדיקת החיוּת עברה — אין צורך לשנות דבר")

        preview_token = None
        if best and best.get("frame") in captured_frames:
            preview = captured_frames[best["frame"]]
            h, w = preview.shape[:2]
            encoded_ok, encoded = cv2.imencode(
                ".jpg", preview, [cv2.IMWRITE_JPEG_QUALITY, 88],
            )
            if encoded_ok:
                with capture_preview_lock:
                    capture_previews[camera] = (time.time(), encoded.tobytes())
                    for old_camera, (saved_at, _) in list(capture_previews.items()):
                        if time.time() - saved_at > 120:
                            capture_previews.pop(old_camera, None)
                preview_token = int(time.time() * 1000)
        return {
            "camera": camera, "width": w, "height": h, "profile": profile,
            "faces": candidates, "best": best, "frames_checked": frame_count,
            "state": state, "message": message,
            "liveness": liveness_result,
            "guidance": guidance,
            "preview_url": (
                f"api/intercom/{camera}/capture/preview?_={preview_token}"
                if preview_token is not None else None
            ),
            "unlock_policy": "second_factor_required" if profile["require_second_factor"] else "face_only_blocked",
        }

    @app.get("/api/visits")
    def visits(person: str = "", days: int = 30, limit: int = 200):
        service = getattr(processor, "visits", None)
        if service is None:
            return {"visits": [], "camera_roles_configured": False}
        role_profiles = processor.camera_profiles.all()
        return {
            "visits": service.list(person=person or None, days=days, limit=limit),
            "camera_roles_configured": any(
                item.get("role") != "observation" for item in role_profiles.values()
            ),
        }

    @app.get("/api/search")
    def search(q: str = "", limit: int = 50):
        if processor.audit is None:
            return {"events": []}
        service = getattr(processor, "ai_context", None)
        if service is None:
            rows = processor.audit.context_events(limit=limit)
            for row in rows:
                row.pop("_embedding", None)
            return {"events": rows}
        return {"events": service.search(q, limit=max(1, min(limit, 200)))}

    @app.get("/api/audit/{event_id}")
    def audit_detail(event_id: str):
        if processor.audit is None:
            raise HTTPException(404, "Audit is not available")
        detail = processor.audit.event_detail(event_id)
        if detail is None:
            raise HTTPException(404, "Unknown event")
        return detail

    class GroundTruthBody(BaseModel):
        label: str

    @app.post("/api/audit/{event_id}/ground-truth")
    def ground_truth(event_id: str, body: GroundTruthBody, request: Request):
        labels = {person["name"] for person in gallery.persons().values()}
        if body.label != UNKNOWN_LABEL and body.label not in labels:
            raise HTTPException(400, "Ground truth must be a known person or __unknown__")
        if processor.audit is None:
            raise HTTPException(404, "Audit is not available")
        detail = processor.audit.event_detail(event_id)
        if detail is None:
            raise HTTPException(404, "Unknown event")
        if detail["event"]["status"] == "processing":
            raise HTTPException(409, "Wait for the event to finish before labeling it")
        reviewer = (
            request.headers.get("x-remote-user-name")
            or request.headers.get("x-forwarded-user") or "operator"
        )
        if not processor.audit.set_ground_truth(event_id, body.label, reviewer):
            raise HTTPException(404, "Unknown event")
        return {"ok": True, "event_id": event_id, "label": body.label}

    @app.post("/api/audit/{event_id}/undo")
    def undo_ground_truth(event_id: str, request: Request):
        if processor.audit is None:
            raise HTTPException(404, "Audit is not available")
        reviewer = (
            request.headers.get("x-remote-user-name")
            or request.headers.get("x-forwarded-user") or "operator"
        )
        restored = processor.audit.undo_ground_truth(event_id, reviewer)
        if restored is None:
            raise HTTPException(409, "No previous review is available")
        return {"ok": True, "label": restored or None}

    @app.get("/api/calibration")
    def calibration():
        if processor.audit is None:
            return {"ready": False, "sample_warning": "Audit is not available"}
        return build_calibration_report(
            processor.audit.labeled_events(),
            current_threshold=processor.match_thr,
            current_margin=processor.match_margin,
            confirmations=processor.min_confirmations,
            target_far=float(cfg["faceid"].get("calibration_target_far", 0.01)),
            unknown_threshold=processor.unknown_thr,
        )

    class CalibrationChoice(BaseModel):
        model_config = ConfigDict(extra="forbid")
        threshold: float
        margin: float

    @app.post("/api/calibration/apply")
    async def apply_calibration(body: CalibrationChoice, request: Request):
        """7.6.16: only the recommendation as it stands now, worked out again here from the present
        labels and settings. Settings can still be chosen by hand on the settings page."""
        report = await run_in_threadpool(calibration)
        proposed = report.get("recommended")
        if not report.get("security_ready"):
            raise HTTPException(409, "not_enough_events")
        if not proposed or (proposed["threshold"], proposed["margin"]) != (round(body.threshold, 3), round(body.margin, 3)):
            raise HTTPException(409, "recommendation_changed")
        from .access1_admin import require_pairing_admin
        await require_pairing_admin(request)
        updates = {"match_threshold": proposed["threshold"], "match_margin": proposed["margin"]}
        await run_in_threadpool(_apply_settings, updates)
        return {"ok": True, "applied": updates}

    @app.post("/api/cameras/settings/start-over")
    async def start_camera_settings_over(request: Request):
        """7.6.19: only for a damaged settings file: it is kept aside and every camera starts anew."""
        from .access1_admin import require_pairing_admin
        await require_pairing_admin(request)
        kept = await run_in_threadpool(processor.camera_profiles.set_damaged_aside)
        if kept is None:
            raise HTTPException(409, "קובץ ההגדרות תקין")
        return {"ok": True, "kept_as": kept}

    @app.get("/api/health")
    def health(request: Request):
        session = getattr(request.state, "faceid_session", {})
        if session.get("enforced") and session.get("role") != "admin":
            return {"status":"ok","version":edition.build(),"queue":len(list((data_dir / "unknowns").glob("*.json")))}
        # "queue" ist die Review-Queue — das ist es, was der Header zeigt. Die interne
        # Verarbeitungs-Warteschlange steht separat unter "processing".
        # 7.6.11: health stays answering while the history is busy; it says so instead.
        try:
            jobs = processor.audit.pending_jobs() if processor.audit else []
            history = "ok"
        except sqlite3.OperationalError:
            jobs, history = None, "busy"
        writers = processor.history_status() if hasattr(processor, "history_status") else None
        observer = getattr(processor, "stream_observations", None)
        return {"status": "ok", "version": edition.build(),
                "history": {"database": history, **(writers or {}),
                            "wake_ups_decided_without_history": getattr(observer, "history_unanswered", 0)},
                "persons": len(gallery.persons()),
                "damaged_people": damaged if isinstance(damaged := getattr(gallery, "damaged", None), list) else [],
                "camera_settings_damaged": getattr(processor, "camera_profiles", None) is not None
                                           and processor.camera_profiles.unreadable() is True,
                "queue": len(list((data_dir / "unknowns").glob("*.json"))),
                "processing": processor.queue.qsize(),
                "performance": processor.performance() if hasattr(processor, "performance") else {},
                "open_events": len(processor.events),
                "pending_jobs": len(jobs) if jobs is not None else None,
                "engine": engine.health() if hasattr(engine, "health") else {},
                "ai": (processor.ai_context.health()
                       if getattr(processor, "ai_context", None) else {"enabled": False}),
                "mqtt": (processor.mqtt_health() if hasattr(processor, "mqtt_health")
                         else {"connected": None}),
                "integrations": (processor.dispatcher.health()
                                 if getattr(processor, "dispatcher", None) else {}),
                "media": (processor.media_store.report()
                          if getattr(processor, "media_store", None) else None),
                "frames": (processor.frame_distributor.report()
                           if getattr(processor, "frame_distributor", None) else None),
                "body": (processor.body_recognition.status()
                         if getattr(processor, "body_recognition", None) else None),
                "vision": (processor.vision_advisor.status()
                           if getattr(processor, "vision_advisor", None) else None),
                "liveness": (processor.liveness.status()
                             if getattr(processor, "liveness", None) else None),
                "access": (processor.access_control.policy()
                           if getattr(processor, "access_control", None) else None),
                "schema": getattr(processor, "migration", None),
                "watchdog": (processor.runtime_health.report()
                             if getattr(processor, "runtime_health", None) else None),
                "frigate": {
                    "configured": bool(getattr(processor.frigate, "configured", False)),
                    "secure_mode": processor.frigate.secure_mode,
                    "authenticated": bool(processor.frigate.username),
                    "tls_verified": bool(processor.frigate.verify_tls),
                },
                "setup": _setup_summary(),
                "suggest_threshold": float(cfg["faceid"].get("suggest_threshold", 0.40))}

    def _setup_summary():
        from . import setup_wizard
        value = setup_wizard.SetupState(data_dir).read()
        statuses = [setup_wizard.camera_status(value, camera) for camera in value["cameras"]]
        return {"state": value["state"],
                "setup_mode": list(getattr(processor, "setup_missing", []) or []),
                "cameras_to_check": sorted(item["camera"] for item in statuses
                                           if item["status"] in ("changed", "unvalidated"))}

    from .setup_api import register as register_setup
    register_setup(app, cfg, engine, gallery, processor, data_dir)
    # 6.9.8 resources view, floating dial preference and native detector test (measurement only).
    from .resources import register as register_resources
    register_resources(app, processor, engine, data_dir)
    return app
