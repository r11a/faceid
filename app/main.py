"""FaceID — Gesichtserkennung für Frigate/HA. Start: python -m app.main"""
import json
import logging
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
import yaml

from . import ENTRY8, ENTRY8_DOOR, edition, logbuffer
from .diagnostic_mode import DIAGNOSTIC_ONLY, OPENVINO_TEST_BUILD, start_operational_services
from .engine import FaceEngine
from .frigate_api import FrigateAPI
from .gallery import Gallery
from .mqtt_listener import EventProcessor
from .webui import build_app
from .backup_util import start_auto_backup, validate_backup_dir
from .engine_watch import EngineWatch
from .audit import AuditStore
from .alerting import AlertStore
from .scenarios import ScenarioManager
from .reid import AppearanceReID
from .integrations import IntegrationDispatcher
from .ai_context import AIContextService
from .media_store import EventMediaStore
from .frigate_sync import FrigateGallerySync
from .frame_distributor import FrameDistributor
from .body_recognition import BodyRecognitionService
from .vision_advisor import VisionAdvisor
from .runtime_health import RuntimeHealth
from .camera_profiles import CameraProfiles
from .visits import VisitService
from .liveness import LivenessDetector
from .access_control import AccessControl
from .registration_permissions import RegistrationPermissions
from .guest_access import GuestAccess
from .site_intelligence import SiteIntelligence
from .migrations import run_migrations
from . import restore, setup_wizard

BASE = Path(__file__).resolve().parent.parent

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logbuffer.install()   # damit die Weboberflaeche das Log zeigen kann
log = logging.getLogger("faceid")


def parse_camera_graph(value) -> dict:
    """Accept native YAML maps and the JSON string emitted by add-on 6.1.0."""
    if isinstance(value, str):
        if not value.strip():
            return {}
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("faceid.camera_graph must contain a valid JSON object") from exc
    if value is None:
        return {}
    if not isinstance(value, dict) or any(
        not isinstance(camera, str) or not isinstance(neighbors, list)
        or any(not isinstance(neighbor, str) for neighbor in neighbors)
        for camera, neighbors in value.items()
    ):
        raise ValueError("faceid.camera_graph must map camera names to lists of camera names")
    return value


def restore_audit(data_dir):
    """Put a restored history in place before anything opens it."""
    restore_request_journal(data_dir)
    pending = data_dir / "audit.restore-pending"
    if not pending.is_file():
        return
    # Rows the old database had not merged yet must never be applied to the restored one.
    for name in ("audit.db-wal", "audit.db-shm"):
        (data_dir / name).unlink(missing_ok=True)
    pending.replace(data_dir / "audit.db")
    log.warning("restored audit history from the previous backup before opening the database")


def restore_request_journal(data_dir):
    """7.6.12: a restored Access1 request journal keeps every request and door claim recorded
    since the backup (read with their WAL), so no request is ever sent again after a restore."""
    from .access1_journal import FILE_NAME, merge_restored
    pending = data_dir / "access1-requests.restore-pending"
    if not pending.is_file():
        return
    current = data_dir / FILE_NAME
    try:
        merge_restored(pending, current)
    except Exception:
        # A damaged file never replaces the working journal; it is kept aside for a look.
        pending.replace(data_dir / "access1-requests.restore-rejected")
        log.error("the restored Access1 request journal could not be read; the current one is kept")
        return
    for name in (FILE_NAME + "-wal", FILE_NAME + "-shm"):
        (data_dir / name).unlink(missing_ok=True)
    pending.replace(current)
    log.warning("restored the Access1 request journal from the previous backup, with the requests since")


def main():
    # 7.6.6: the video readers wait at most 0.5 ms (Python's default is 5) for a busy thread.
    sys.setswitchinterval(0.0005)
    cfg = yaml.safe_load((BASE / "config.yaml").read_text())
    data_dir = BASE / "data"
    if ENTRY8:
        from addon_runtime import prepare_directory
        if DIAGNOSTIC_ONLY == ENTRY8_DOOR or OPENVINO_TEST_BUILD != DIAGNOSTIC_ONLY or edition.standalone():
            raise RuntimeError("Inconsistent Entry 8 build")
        prepare_directory(data_dir)
    restore.recover(data_dir)       # 7.6.19: undo a restore that did not finish
    restore_audit(data_dir)
    # 6.9.0: undo a setup apply that did not finish, then record the setup state
    # before anything below creates files (an upgrade is told apart from a blank install).
    setup_wizard.recover_interrupted_apply(data_dir)
    setup_state = setup_wizard.SetupState(data_dir)
    setup_state.initialize(setup_wizard.existing_install(data_dir))
    migration = run_migrations(data_dir)
    if migration["changed"]:
        log.warning("data migration completed; recovery backup: %s", migration["backup"])
    # Live-editierbare Einstellungen (Settings-Tab) liegen als Overlay in data/settings.json
    # und gewinnen über config.yaml — persistent auch beim Add-on (config.yaml wird dort
    # bei jedem Start neu generiert, /data überlebt).
    settings_f = data_dir / "settings.json"
    if settings_f.exists():
        try:
            cfg.setdefault("faceid", {}).update(json.loads(settings_f.read_text()))
        except (json.JSONDecodeError, OSError):
            log.warning("settings.json unreadable — ignoring it")
    # Frigate/MQTT connection set in the FaceID UI wins over the add-on options.
    if setup_wizard.merge_connection(cfg, data_dir):
        log.info("Using the Frigate/MQTT connection saved in FaceID setup")
    setup_missing = setup_wizard.missing_connections(cfg)
    if edition.external_recorder():
        # Standalone, external NVR: no Frigate or broker on this server by design; FaceID's
        # own wake-up runs alone. Leftover Frigate/MQTT settings (e.g. from the Frigate
        # profile or saved in setup) are not used.
        cfg["frigate"] = {**(cfg.get("frigate") or {}), "url": ""}
        cfg["mqtt"] = {**(cfg.get("mqtt") or {}), "host": ""}
        log.info("External recorder: Frigate and MQTT are not used on this server")
    if cfg["faceid"].get("backup_enabled") or cfg["faceid"].get("backup_dir"):
        validate_backup_dir(data_dir, Path(cfg["faceid"].get("backup_dir") or (data_dir / "backups")))
    if ENTRY8:
        from addon_runtime import load_runtime
        engine, gallery = load_runtime(data_dir, BASE / "models", cfg["faceid"])
    else:
        log.info("loading InsightFace (buffalo_l) …")
        engine = FaceEngine(
            det_size=int(cfg["faceid"].get("det_size", 640)),
            backend=str(cfg["faceid"].get("backend", "auto")),
            cpu_threads=cfg["faceid"].get("cpu_threads"),
            cpu_allow_spinning=cfg["faceid"].get("cpu_allow_spinning"),
            gpu_precision=cfg["faceid"].get("openvino_gpu_precision") or "f16",
            gpu_overlap=cfg["faceid"].get("openvino_gpu_overlap") is not False,
            native_cache_dir=Path.home() / "openvino-cache",
        )
        gallery = Gallery(data_dir,
                          top_k=int(cfg["faceid"].get("match_top_k", 3)),
                          max_per_person=int(cfg["faceid"].get("max_faces_per_person", 40)))
    gallery.review_queue_max_total = int(cfg["faceid"].get("review_queue_max_total", 200))
    gallery.review_queue_max_per_cluster = int(cfg["faceid"].get("review_queue_max_per_cluster", 12))
    gallery.review_queue_retention_days = int(cfg["faceid"].get("review_queue_retention_days", 14))
    gallery.review_queue_dedupe_days = int(cfg["faceid"].get("review_queue_dedupe_days", 7))
    queue_cleanup = gallery.prune_unknown_queue()
    if queue_cleanup["removed"]:
        log.info("review queue bounded: removed %d redundant crops; %d representative samples remain",
                 queue_cleanup["removed"], queue_cleanup["remaining"])
    frigate_cfg = cfg["frigate"]
    frigate = FrigateAPI(
        str(frigate_cfg.get("url") or ""),
        username=str(frigate_cfg.get("username") or ""),
        password=str(frigate_cfg.get("password") or ""),
        verify_tls=bool(frigate_cfg.get("verify_tls", True)),
    )
    frigate.live_frames.observation_linger = max(0.0, min(3600.0, float(
        cfg["faceid"].get("stream_warm_seconds", 0))))
    from . import live_frames
    live_frames.DECODE_THREADS = max(1, min(4, int(cfg["faceid"].get("stream_decode_threads", 2))))
    live_frames.GPU_DECODE = bool(cfg["faceid"].get("stream_gpu_decode", True))
    live_frames.DECODE_WIDTH = max(0, min(4096, int(cfg["faceid"].get("stream_decode_width", 0))))
    # 6.9.9 test toggle (Settings page): 6.9.5 strict lag check; off is exactly 6.9.4.
    live_frames.STRICT_LAG = cfg["faceid"].get("stream_lag_check") != "follow"
    if live_frames.STRICT_LAG:
        log.warning("Stream readers: 6.9.5 strict lag check ON (test toggle on the Settings page)")
    log.info("Stream readers: warm hold %.0f s after an event, %s decode%s, %d CPU decoder threads",
             frigate.live_frames.observation_linger,
             "GPU (VAAPI) when available" if live_frames.GPU_DECODE else "CPU",
             f" at {live_frames.DECODE_WIDTH} px" if live_frames.GPU_DECODE and live_frames.DECODE_WIDTH else "",
             live_frames.DECODE_THREADS)
    media_store = EventMediaStore(
        data_dir, frigate,
        max_clip_bytes=int(cfg["faceid"].get("media_max_clip_mb") or 150) * 1_000_000,
        max_cache_bytes=int(cfg["faceid"].get("media_cache_mb") or 1000) * 1_000_000,
        retention_hours=float(cfg["faceid"].get("media_retention_hours") or 24),
    )
    frame_distributor = FrameDistributor(
        data_dir, media_store,
        decode_mode=str(cfg["faceid"].get("video_decode", "auto")),
        max_frames=int(cfg["faceid"].get("clip_max_frames", 24)),
    )
    body_recognition = BodyRecognitionService(
        data_dir,
        model_path=str(cfg["faceid"].get("body_model_path") or "/opt/faceid/models/dinov2-small.onnx"),
        enabled=bool(cfg["faceid"].get("body_enabled", False)),
        threshold=float(cfg["faceid"].get("body_threshold", .72)),
        confirmations=int(cfg["faceid"].get("body_confirmations", 3)),
        consensus_window=float(cfg["faceid"].get("body_consensus_window", 300)),
    )
    vision_advisor = VisionAdvisor(
        data_dir, frame_distributor,
        enabled=bool(cfg["faceid"].get("vision_advisor_enabled", False)),
        url=str(cfg["faceid"].get("ai_url", "http://localhost:11434")),
        model=str(cfg["faceid"].get("ai_vision_model", "gemma3:4b")),
        timeout=float(cfg["faceid"].get("ai_timeout", 60)),
    )
    audit = AuditStore(
        data_dir / "audit.db",
        retention_days=int(cfg["faceid"].get("audit_retention_days", 90)),
    )
    media_store.metadata_resolver = audit.event_metadata
    audit.prune_evidence(
        int(cfg["faceid"].get("known_evidence_days", 30)),
        int(cfg["faceid"].get("unknown_evidence_days", 14)),
        int(cfg["faceid"].get("known_evidence_max", 300)),
        int(cfg["faceid"].get("unknown_evidence_max", 300)),
    )
    f = cfg["faceid"]
    camera_graph = parse_camera_graph(f.get("camera_graph"))
    scenario_manager = ScenarioManager(
        audit,
        window_seconds=float(f.get("scenario_window", 90)),
        camera_graph=camera_graph,
    )
    reid = None
    if bool(f.get("reid_enabled", True)):
        reid = AppearanceReID(
            ttl_seconds=float(f.get("reid_ttl", 180)),
            threshold=float(f.get("reid_threshold", 0.90)),
            camera_graph=camera_graph,
        )
    dispatcher = IntegrationDispatcher(
        webhook_urls=f.get("webhook_urls") or [],
        cooldown_seconds=float(f.get("automation_cooldown", 60)),
    )
    ai_context = AIContextService(
        audit,
        enabled=bool(f.get("ai_enabled", False)),
        url=str(f.get("ai_url", "http://localhost:11434")),
        vision_model=str(f.get("ai_vision_model", "gemma3:4b")),
        embedding_model=str(f.get("ai_embedding_model", "embeddinggemma")),
        timeout=float(f.get("ai_timeout", 45)),
    )
    processor = EventProcessor(
        cfg, engine, gallery, frigate, audit=audit,
        scenario_manager=scenario_manager, reid=reid,
        dispatcher=dispatcher, ai_context=ai_context, media_store=media_store,
        frame_distributor=frame_distributor, body_recognition=body_recognition,
    )
    # A lone person event may bind the one face inside Frigate's live person box.
    processor.box_association = bool(cfg["faceid"].get("frigate_box_association", True))
    # Per-sample audit rows and review images are written by a background writer.
    processor.audit_async = True
    audit.keep_open = True
    # 7.6.11: the history store's small follow-up writes join the same ordered writer.
    audit.defer = lambda fn, *args, key=None, **kwargs: processor._audit_later(
        fn, *args, _key=key, _final=key is None, **kwargs)
    processor.frigate_sync = FrigateGallerySync(data_dir, gallery, engine, frigate)
    processor.camera_profiles = CameraProfiles(
        data_dir / "camera_profiles.json", default_min_face_px=processor.min_face_px
    )
    processor.camera_profiles.expire_shadows()
    live_frames.CAMERA_DECODE = processor.camera_profiles.decode_map()
    if frigate is not None:
        frigate.restream_overrides = processor.camera_profiles.restream_map()  # 6.9.8 stream picker
    from .face_search import recognition_active
    processor.setup_missing = setup_missing
    processor.setup_walk_test = setup_wizard.WalkTest(
        revision=lambda camera: setup_wizard.walk_profile_revision(processor.camera_profiles, camera))
    processor.setup_geometry = setup_wizard.GeometryMonitor(
        data_dir, setup_state, frigate, processor.camera_profiles,
        enabled=processor.camera_enabled, busy=lambda: recognition_active(processor))
    processor.alerts = AlertStore(audit, gallery, processor)
    processor.visits = VisitService(
        audit, processor.camera_profiles,
        gap_minutes=int(f.get("visit_gap_minutes", 15)),
    )
    processor.guest_access = GuestAccess(
        data_dir,
        threshold=float(f.get("guest_match_threshold", max(.62, processor.match_thr + .08))),
        margin=float(f.get("guest_match_margin", max(.12, processor.match_margin))),
    )
    processor.access_control = AccessControl(
        data_dir / "access_control.json",
        enabled=bool(f.get("access_control_enabled", False)),
        guests=processor.guest_access,
    )
    processor.registration_permissions = RegistrationPermissions(processor)
    processor.site_intelligence = SiteIntelligence(
        data_dir / "site_map.json", audit, processor.camera_profiles, processor.visits,
    )
    processor.liveness = LivenessDetector(
        model_path=str(f.get("liveness_model_path") or "/opt/faceid/models/liveness.onnx"),
        enabled=bool(f.get("liveness_enabled", True)),
        threshold=float(f.get("liveness_threshold", 0.5)),
        required_frames=int(f.get("liveness_required_frames", 3)),
        cpu_threads=engine.cpu_threads,
        cpu_allow_spinning=engine.cpu_allow_spinning,
    )
    if processor.liveness.enabled and not processor.liveness.prepare():
        if ENTRY8:
            raise RuntimeError("Entry 8 requires verified liveness")
        log.warning("Liveness runtime unavailable at startup; required liveness remains blocking")
    processor.migration = migration
    processor.vision_advisor = vision_advisor
    processor.runtime_health = RuntimeHealth(data_dir, processor)
    from .face_search import FaceSearch, recognition_active
    processor.face_search = FaceSearch(audit, gallery, engine,
                                       live_activity=lambda: recognition_active(processor))
    if not DIAGNOSTIC_ONLY:
        processor.face_search.start_index(automatic=True)
    from .access1 import Access1Integration
    processor.access1 = None
    # 7.6.16: a door permission belongs to one Access1 pairing; every change of it counts at once.
    processor.camera_profiles.door_pairing = lambda: getattr(processor.access1, "pairing", None)
    if frigate is not None:     # 7.6.18: and to the Frigate it was given for
        processor.camera_profiles.door_frigate = lambda: urlsplit(frigate.base).hostname
    processor.camera_profiles.on_change = lambda: processor.access1 and processor.access1.grants_changed()
    def start_connector():
        if OPENVINO_TEST_BUILD:
            log.warning("OPENVINO TEST BUILD: Access1 connector is disabled")
            return
        try:
            processor.access1 = Access1Integration(data_dir, audit, gallery=gallery,
                processor=processor, options=f.get('access1_connector') or {})
            processor.access1.start()
        except Exception:
            log.error('Optional Access1 module unavailable; recognition continues unchanged')
    if setup_missing:
        processor.diagnostic_only = DIAGNOSTIC_ONLY
        log.warning("SETUP MODE: %s not configured - recognition and Access1 are not started. "
                    "Open FaceID from the %s to finish setup.",
                    " and ".join(name.upper() if name == "mqtt" else name.capitalize() for name in setup_missing),
                    "Access1 menu" if edition.standalone() else "Home Assistant sidebar")
    elif not start_operational_services(processor,start_connector):
        log.warning('DIAGNOSTIC-ONLY BUILD: automatic recognition and Access1 connector are NOT started; saved settings unchanged')
    if setup_wizard.frigate_configured(cfg):
        processor.setup_geometry.start()
    if not setup_missing and not DIAGNOSTIC_ONLY:
        from .keep_open import KeepOpen
        processor.keep_open = KeepOpen(processor)
        processor.keep_open.start()
    log.info("effective configuration: %s", json.dumps(
        setup_wizard.effective_config(cfg, processor, engine, gallery), sort_keys=True, default=str))
    EngineWatch(engine, data_dir, idle=lambda: not recognition_active(processor)).start()

    def clean_history():
        audit.prune(int(cfg["faceid"].get("audit_retention_days", 90)))
        audit._prune_current()
    start_auto_backup(cfg["faceid"], data_dir, clean_history)
    app = build_app(cfg, engine, gallery, processor, data_dir, BASE / "static")
    if edition.standalone():
        # Standalone: the Access1 sign-in guards the whole UI (standalone_auth).
        from .standalone_auth import serve
        serve(app, int(cfg["faceid"].get("port", 8600)))
        # Restart and stop: leave even if a worker thread is still running; Docker restarts.
        os._exit(0)
    # 7.1.0: never take the client address from forwarded headers; the ingress check
    # (access1_admin) must see the real peer address.
    uvicorn.run(app, host="0.0.0.0", port=int(cfg["faceid"].get("port", 8600)), log_level="warning",
                proxy_headers=False)


if __name__ == "__main__":
    main()
