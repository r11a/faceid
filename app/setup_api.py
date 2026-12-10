"""6.9.0 setup endpoints. Every route requires the verified Home Assistant administrator."""
import logging
import os
import threading

import requests
from fastapi import Depends, HTTPException

from .camera_profiles import MAX_NATIVE_CAMERAS, NATIVE_KEYS
from . import live_frames
from . import setup_wizard as setup
from .access1_admin import require_setup_admin

log = logging.getLogger("faceid.setup")


def register(app, cfg, engine, gallery, processor, data_dir):
    admin = [Depends(require_setup_admin)]
    state = setup.SetupState(data_dir)

    def geometry():
        return getattr(processor, "setup_geometry", None)

    def enabled(camera):
        check = getattr(processor, "camera_enabled", None)
        return bool(check(camera)) if callable(check) else True

    def known_camera(camera):
        config = processor.frigate.config() if getattr(processor, "frigate", None) else None
        names = set(((config or {}).get("cameras") or {}))
        profiles = getattr(processor, "camera_profiles", None)
        names |= set(profiles.all()) if profiles else set()
        if camera not in names:
            raise HTTPException(404, "Unknown camera")

    @app.get("/api/setup/status", dependencies=admin)
    def setup_status():
        value = state.read()
        return {"schema_version": value["schema_version"], "state": value["state"],
                "completed_at": value.get("completed_at"),
                "setup_mode": list(getattr(processor, "setup_missing", []) or []),
                "cameras": [setup.camera_status(value, camera) for camera in sorted(value["cameras"])],
                "rollback_available": setup.rollback_available(data_dir)}

    @app.get("/api/setup/discover", dependencies=admin)
    def setup_discover():
        return setup.discover(cfg, getattr(processor, "frigate", None), engine, enabled)

    # 6.10.0: what wakes FaceID per camera, and FaceID-only cameras (direct RTSP, not in Frigate).
    def profiles_store():
        store = getattr(processor, "camera_profiles", None)
        if store is None:
            raise HTTPException(503, "Camera profiles unavailable")
        return store

    def native_source():
        observer = getattr(processor, "stream_observations", None)
        return getattr(observer, "native", None)

    def native_sync():
        native = native_source()
        if native is not None and native.running.is_set():
            native.sync()

    def frigate_cameras():
        config = processor.frigate.config() if getattr(processor, "frigate", None) else None
        return set(((config or {}).get("cameras") or {}))

    @app.get("/api/setup/native", dependencies=admin)
    def native_status():
        store = profiles_store()
        native = native_source()
        return {"max_cameras": MAX_NATIVE_CAMERAS, "direct_cameras": store.direct_cameras(),
                "wakeup": {camera: {key: profile[key] for key in NATIVE_KEYS}
                           for camera in sorted(store.all()) for profile in (store.get(camera),)},
                "triggers": native.report() if native is not None else {},
                "running": bool(native is not None and native.running.is_set())}

    @app.post("/api/setup/native", dependencies=admin)
    def native_add(body: dict):
        name = str(body.get("name") or "").strip()
        if name in frigate_cameras():
            raise HTTPException(409, "a Frigate camera already has this name")
        try:
            profile = profiles_store().add_direct_camera(name, str(body.get("url") or ""))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        native_sync()
        log.info("setup: %s added as a FaceID-only camera (FaceID wake-up, direct stream)", profile["camera"])
        return {"camera": profile["camera"]}

    @app.delete("/api/setup/native/{camera}", dependencies=admin)
    def native_remove(camera: str):
        try:
            profiles_store().remove_direct_camera(camera)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        native_sync()
        log.info("setup: FaceID-only camera %s removed", camera)
        return {"removed": camera}

    @app.post("/api/setup/cameras/{camera}/wakeup", dependencies=admin)
    def native_wakeup(camera: str, body: dict):
        known_camera(camera)
        try:
            result = profiles_store().set_wakeup(camera, event_source=body.get("event_source"),
                                                 native_shadow=body.get("native_shadow"),
                                                 trigger_fps=body.get("trigger_fps"),
                                                 rewake_seconds=body.get("rewake_seconds"))
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        native_sync()
        log.info("setup: %s wake-up %s%s", camera, result["event_source"],
                 " (shadow)" if result["native_shadow"] else "")
        return {key: result[key] for key in ("camera", *NATIVE_KEYS)}

    def refresh_streams(profiles):
        if profiles is not None:
            # Takes effect when each camera's stream reader is next opened.
            live_frames.CAMERA_DECODE = profiles.decode_map()
            if getattr(processor, "frigate", None) is not None:
                processor.frigate.restream_overrides = profiles.restream_map()

    @app.post("/api/setup/cameras/{camera}/probe", dependencies=admin)
    def setup_probe(camera: str, body: dict | None = None):
        known_camera(camera)
        alias = (body or {}).get("alias")
        if alias is None:
            url = processor.frigate.live_url(camera)
        else:
            # 6.9.8 stream picker: only a restream listed for this camera may be probed.
            config = processor.frigate.config() or {}
            streams = ((config.get("go2rtc") or {}).get("streams")) or {}
            choices = setup.stream_candidates(camera, (config.get("cameras") or {}).get(camera) or {}, streams)
            if alias not in {item["alias"] for item in choices}:
                raise HTTPException(400, "Unknown restream for this camera")
            url = processor.frigate.restream_url(alias)
        result = setup.probe_stream(url)
        if not result.get("ok"):
            # Manual fallback: the operator enters width / fps / codec instead.
            return {**result, "manual": True}
        detect = (((processor.frigate.config() or {}).get("cameras") or {}).get(camera) or {}).get("detect") or {}
        box = setup.box_mapping_ok(result["width"], result["height"], detect.get("width"), detect.get("height"))
        return {**result, "recommendation": setup.recommend(result), "box_matching": box,
                "detect": {"width": detect.get("width"), "height": detect.get("height")}}

    @app.post("/api/setup/recommend", dependencies=admin)
    def setup_recommend(body: dict):
        try:
            return setup.recommend({"width": body.get("width"), "fps": body.get("fps"),
                                    "codec": body.get("codec")})
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/setup/apply", dependencies=admin)
    def setup_apply(body: dict):
        profiles = getattr(processor, "camera_profiles", None)
        try:
            result = setup.apply_setup(data_dir, profiles, body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        refresh_streams(profiles)
        log.info("setup: applied %s", ", ".join(result["applied"]))
        return result

    @app.post("/api/setup/rollback", dependencies=admin)
    def setup_rollback():
        try:
            result = setup.rollback(data_dir)
        except LookupError as exc:
            raise HTTPException(409, str(exc)) from None
        refresh_streams(getattr(processor, "camera_profiles", None))
        log.warning("setup: rolled back %s", ", ".join(result["restored"]))
        return {**result, "restart_required": True}

    @app.post("/api/setup/cameras/{camera}/validate", dependencies=admin)
    def setup_validate(camera: str):
        monitor = geometry()
        if monitor is None:
            raise HTTPException(503, "Geometry check unavailable")
        try:
            return monitor.accept(camera)
        except LookupError as exc:
            raise HTTPException(409, str(exc)) from None

    def walk_test():
        test = getattr(processor, "setup_walk_test", None)
        if test is None:
            raise HTTPException(503, "Walk test unavailable")
        return test

    @app.get("/api/setup/walk-test", dependencies=admin)
    def setup_walk_test_status():
        return walk_test().status()

    @app.post("/api/setup/walk-test", dependencies=admin)
    def setup_walk_test_start(body: dict):
        camera = body.get("camera")
        known_camera(camera)
        try:
            return walk_test().start(camera, body.get("seconds", 120))
        except setup.WalkTestConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/setup/walk-test/stop", dependencies=admin)
    def setup_walk_test_stop(body: dict | None = None):
        session = body or {}
        try:
            return walk_test().stop(session.get("camera"), session.get("started_at"))
        except setup.WalkTestConflict as exc:
            raise HTTPException(409, str(exc)) from None

    # 6.9.3 site export / import (secret-free; import previewed, then journaled like apply).
    @app.get("/api/setup/export", dependencies=admin)
    def setup_export():
        from . import VERSION
        site = setup.export_site(cfg, data_dir, getattr(processor, "camera_profiles", None), VERSION)
        log.info("setup: site exported (%d cameras)", len(site["cameras"]))
        return site

    @app.post("/api/setup/import", dependencies=admin)
    def setup_import(body: dict):
        frigate = getattr(processor, "frigate", None)
        config = frigate.config() if frigate else None
        names = set((config or {}).get("cameras") or {}) if config else None
        profiles = getattr(processor, "camera_profiles", None)
        apply = body.get("apply") is True
        try:
            result = setup.import_site(cfg, data_dir, profiles, body.get("site"), names, apply=apply)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if result["applied"]:
            refresh_streams(profiles)
            log.info("setup: site imported: %s", ", ".join(result["applied"]))
        return result

    @app.post("/api/setup/complete", dependencies=admin)
    def setup_complete():
        import time
        value = state.update(lambda v: v.update(state="completed", completed_at=time.time()))
        return {"state": value["state"], "completed_at": value["completed_at"]}

    @app.get("/api/setup/effective", dependencies=admin)
    def setup_effective():
        return setup.effective_config(cfg, processor, engine, gallery)

    @app.post("/api/setup/restart", dependencies=admin)
    def setup_restart():
        token = os.environ.get("SUPERVISOR_TOKEN", "")
        if not token:
            raise HTTPException(503, "Restart through Home Assistant is unavailable")

        def restart():
            try:
                requests.post("http://supervisor/addons/self/restart",
                              headers={"Authorization": f"Bearer {token}"}, timeout=10)
            except requests.RequestException:
                log.warning("setup: add-on restart request failed")
        threading.Timer(0.5, restart).start()
        return {"restarting": True}
