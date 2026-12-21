"""6.9.0 setup endpoints. Every route requires the verified Home Assistant administrator."""
import logging
import os
import threading

import requests
from fastapi import Depends, HTTPException

from .camera_profiles import MAX_NATIVE_CAMERAS, NATIVE_KEYS, SHADOW_KEYS
from . import edition, live_frames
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
                "incomplete_checks": value.get("incomplete_checks", []),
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
                "wakeup": {camera: {key: profile[key] for key in (*NATIVE_KEYS, *SHADOW_KEYS)}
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
                                                 rewake_seconds=body.get("rewake_seconds"),
                                                 shadow_hours=body.get("shadow_hours"))
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        native_sync()
        log.info("setup: %s wake-up %s%s", camera, result["event_source"],
                 " (shadow)" if result["native_shadow"] else "")
        return {key: result[key] for key in ("camera", *NATIVE_KEYS, *SHADOW_KEYS)}

    @app.post("/api/setup/cameras/{camera}/role", dependencies=admin)
    def camera_role(camera: str, body: dict):
        """7.2.0: the camera check saves only the camera's role (its mode stays as it was)."""
        known_camera(camera)
        try:
            result = profiles_store().set_role(camera, body.get("role"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(503, "Camera profiles are unavailable") from None
        log.info("setup: %s role %s", camera, result.get("role"))
        return {"camera": camera, "role": result.get("role"), "mode": result.get("mode")}

    if edition.standalone():
        register_standalone_site(app, admin, cfg, processor, data_dir, profiles_store, native_sync,
                                 frigate_cameras)

    def refresh_streams(profiles):
        if profiles is not None:
            # Takes effect when each camera's stream reader is next opened.
            live_frames.CAMERA_DECODE = profiles.decode_map()
            profiles.on_change()        # 7.6.16: these files were written without the profile store
            if getattr(processor, "frigate", None) is not None:
                processor.frigate.restream_overrides = profiles.restream_map()

    @app.post("/api/setup/cameras/{camera}/probe", dependencies=admin)
    def setup_probe(camera: str, body: dict | None = None):
        known_camera(camera)
        alias = (body or {}).get("alias")
        profiles = getattr(processor, "camera_profiles", None)
        profile, direct_url, _ = profiles.observation_config(camera) if profiles else ({}, "", None)
        direct = profile.get("observation_source") == "direct_rtsp"
        if direct:
            if alias is not None:
                raise HTTPException(400, "Direct cameras do not use Frigate restream aliases")
            if not profile.get("trust_local_video_network") or not direct_url:
                raise HTTPException(409, "Direct camera stream is not configured or trusted")
            url = direct_url
        elif alias is None:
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
        if direct:
            return {**result, "recommendation": setup.recommend(result), "box_matching": None, "detect": {}}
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
        streams = body.get("streams")
        if isinstance(streams, dict) and any(streams.values()):
            # 7.6.17: as the stream test does, only a restream of this camera. 7.6.19: one that
            # cannot be checked is not saved either; a choice already saved may stay.
            config = processor.frigate.config() or {}
            chosen = profiles.restream_map() if profiles is not None else {}
            for camera, alias in streams.items():
                if not alias or alias == chosen.get(camera):
                    continue
                if not config.get("cameras"):
                    raise HTTPException(503, "Frigate לא ענה, ולכן אי אפשר לאמת את הזרם. דבר לא נשמר")
                listed = config["cameras"].get(camera)
                if listed is None or alias not in {item["alias"] for item in setup.stream_candidates(
                        camera, listed, (config.get("go2rtc") or {}).get("streams") or {})}:
                    raise HTTPException(400, "Unknown restream for this camera")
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
            result = setup.rollback(data_dir, getattr(processor, "camera_profiles", None))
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

    # 6.11.0: per-camera readiness, "Use Frigate's setup", and a Finish that needs proof.
    def readiness():
        frigate = getattr(processor, "frigate", None)
        config = frigate.config() if frigate is not None else None
        found = {item["camera"]: item for item in setup.frigate_cameras(
            config, enabled, getattr(frigate, "restream_overrides", None))} if config else {}
        profiles = getattr(processor, "camera_profiles", None)
        value = state.read()
        test = getattr(processor, "setup_walk_test", None)
        proven = getattr(test, "proven", set())
        box_option = bool(getattr(processor, "box_association", False))
        cameras = []
        names = set(name for name, item in found.items() if item["used_by_faceid"])
        names.update(name for name in (profiles.all() if profiles else {}) if enabled(name))
        for camera in sorted(names):
            profile = profiles.get(camera) if profiles is not None else {}
            view = setup.camera_status(value, camera)["status"] if camera in value["cameras"] else "unvalidated"
            item = setup.camera_readiness(camera, found.get(camera), profile, view, box_option, camera in proven)
            if profile.get("observation_source") != "direct_rtsp" and camera not in found:
                item["blockers"].append("frigate_unavailable")
            if profile.get("event_source", "frigate") == "frigate" and not (cfg.get("mqtt") or {}).get("host"):
                item["blockers"].append("mqtt_needed")
            item["ready"] = not item["blockers"]
            cameras.append(item)
        persons = gallery.persons() if gallery is not None else {}
        return {"frigate_reachable": config is not None, "cameras": cameras,
                "people": {"persons": len(persons), "ready": any(
                    int((p or {}).get("count", 0)) >= setup.MIN_PERSON_PHOTOS for p in persons.values())},
                **setup.finish_check(cameras, persons)}

    @app.get("/api/setup/readiness", dependencies=admin)
    def setup_readiness():
        return readiness()

    @app.post("/api/setup/cameras/{camera}/use-frigate", dependencies=admin)
    def setup_use_frigate(camera: str, body: dict):
        known_camera(camera)
        if body.get("trust") is not True:
            raise HTTPException(400, "Tick 'trust the local video network' to use the stream")
        item = next((entry for entry in readiness()["cameras"] if entry["camera"] == camera), None)
        if item is None or item["proposal"] is None:
            raise HTTPException(409, "Nothing to apply for this camera")
        hard = [reason for reason in item["blockers"] if reason in setup.HARD_BLOCKERS]
        if hard:
            raise HTTPException(409, "Fix in Frigate first: " + ", ".join(hard))
        profiles = getattr(processor, "camera_profiles", None)
        try:
            setup.apply_setup(data_dir, profiles, {"sources": {camera: {
                "observation_source": "frigate_restream", "trust_local_video_network": True}}})
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        refresh_streams(profiles)
        view = None
        monitor = geometry()
        if item["proposal"]["approve_view"] and body.get("view_confirmed") is True and monitor is not None:
            # The operator confirmed the picture; approval only when Frigate's box maps onto this stream.
            probe = setup.probe_stream(processor.frigate.live_url(camera))
            detect = (((processor.frigate.config() or {}).get("cameras") or {}).get(camera) or {}).get("detect") or {}
            box = setup.box_mapping_ok(probe.get("width"), probe.get("height"), detect.get("width"),
                                       detect.get("height")) if probe.get("ok") else None
            if box:
                try:
                    monitor.accept(camera)
                    view = "approved"
                except LookupError:
                    view = "probe_failed"
            else:
                view = "shape_mismatch" if box is False else "probe_failed"
        log.info("setup: %s uses Frigate's setup (restream %s, local video trust confirmed%s)",
                 camera, item["proposal"]["restream"], f", view {view}" if view else "")
        return {"camera": camera, "view": view,
                "readiness": next(entry for entry in readiness()["cameras"] if entry["camera"] == camera)}

    @app.post("/api/setup/complete", dependencies=admin)
    def setup_complete(body: dict | None = None):
        import time
        check = readiness()
        override = (body or {}).get("acknowledge_incomplete") is True
        if not check["can_finish"] and not override:
            raise HTTPException(409, {"message": "Setup checks are incomplete", "blockers": check["blockers"]})
        if override:
            log.warning("Setup completed with explicitly acknowledged incomplete checks: %s", check["blockers"])
        value = state.update(lambda v: v.update(state="completed", completed_at=time.time(), incomplete_checks=check["blockers"] if override else []))
        return {"state": value["state"], "completed_at": value["completed_at"]}

    @app.get("/api/setup/effective", dependencies=admin)
    def setup_effective():
        return setup.effective_config(cfg, processor, engine, gallery)

    @app.post("/api/setup/restart", dependencies=admin)
    def setup_restart():
        if edition.standalone():
            # Standalone: FaceID exits and Docker (restart: unless-stopped) starts it again.
            import signal
            threading.Timer(0.5, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
            return {"restarting": True}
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


def register_standalone_site(app, admin, cfg, processor, data_dir, profiles_store, native_sync,
                             frigate_cameras):
    """Standalone edition only. Find cameras on the network and add them to the local
    Frigate (S2.2) or as FaceID-only NVR channels (S4.1), and the live connection test
    (S2.1). The add-on registers none of these routes."""
    from . import site_setup
    site_apply = site_setup.Apply(str(data_dir), getattr(processor, "frigate", None), processor)

    def frigate_client():
        if edition.external_recorder():
            raise HTTPException(409, "External NVR mode")
        frigate = getattr(processor, "frigate", None)
        if frigate is None or not getattr(frigate, "configured", True):
            raise HTTPException(503, "Frigate is not configured")
        return frigate

    @app.get("/api/setup/connections/test", dependencies=admin)
    def setup_connections_test():
        return setup.connection_test(processor)

    @app.get("/api/setup/site/scan", dependencies=admin)
    def site_scan():
        return site_setup.scan()

    @app.post("/api/setup/site/check", dependencies=admin)
    def site_check(body: dict):
        try:
            return site_setup.check_device(str(body.get("ip", "")).strip(), body.get("username", ""),
                                           body.get("password", ""), onvif_url=str(body.get("onvif_url") or ""),
                                           channel=body.get("channel", 1))
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/setup/site/storage", dependencies=admin)
    def site_storage():
        return {"storage": site_setup.storage(frigate_client())}

    @app.get("/api/setup/site/apply", dependencies=admin)
    def site_apply_status():
        return site_apply.status()

    @app.post("/api/setup/site/apply", dependencies=admin)
    def site_apply_start(body: dict):
        frigate_client()
        try:
            return site_apply.start(body)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except LookupError as exc:
            raise HTTPException(410, str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from None
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, str(exc)) from None
        except requests.RequestException:
            raise HTTPException(502, "Frigate did not answer") from None

    @app.post("/api/setup/site/restore", dependencies=admin)
    def site_restore():
        frigate_client()
        try:
            return site_apply.restore()
        except LookupError as exc:
            raise HTTPException(409, str(exc)) from None
        except (PermissionError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/setup/site/native", dependencies=admin)
    def site_native_add(body: dict):
        """A checked camera or NVR channel becomes a FaceID-only camera (the NVR records)."""
        try:
            found = site_setup.candidate(str(body.get("candidate", "")))
        except LookupError as exc:
            raise HTTPException(410, str(exc)) from None
        store = profiles_store()
        used = set(store.all()) | frigate_cameras()
        wanted = body.get("name") or f"nvr_{found['ip'].replace('.', '_')}_ch{found.get('channel', 1)}"
        name = site_setup.safe_name(wanted, used)
        try:
            store.add_direct_camera(name, found["streams"]["main"]["url"])
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
        native_sync()
        log.info("setup: %s added as a FaceID-only camera (FaceID wake-up, direct stream)", name)
        return {"camera": name}
