"""Persistent, per-camera operating profiles for the visual camera studio."""
import json
import hashlib
import re
import threading
import time
from pathlib import Path


ROLES = {"observation", "entry", "exit", "entry_exit", "restricted", "intercom"}
MODES = {"standard", "intercom"}
LIVENESS_MODES = {"off", "advisory", "required", "local_only"}
RECOGNITION_MODES = {"event", "presence", "continuous"}
DECODE_KEYS = ("gpu_decode", "decode_width", "decode_step")
RESTREAM_KEY = "restream_alias"
KEEP_KEY = "keep_open"  # 6.9.9: keep this camera's video connected between events
# 6.10.0 (standalone S4): what wakes FaceID for this camera, and FaceID's own trigger settings.
EVENT_SOURCES = ("frigate", "native")
MAX_NATIVE_CAMERAS = 3
NATIVE_KEYS = ("event_source", "native_shadow", "trigger_fps", "rewake_seconds")
SHADOW_KEYS = ("native_shadow_until", "native_shadow_hours")
SHADOW_HOURS = (1, 24)
DIRECT_KEY = "direct_camera"   # a FaceID-only camera (direct RTSP, not in Frigate)
TRIGGER_FPS = 2.0   # 6.10.2: checks per second while idle (was 4)
_ALIAS = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def valid_alias(value) -> bool:
    """A go2rtc restream name FaceID may connect to (no paths, no credentials)."""
    return isinstance(value, str) and bool(_ALIAS.fullmatch(value)) and value not in (".", "..")


def shadow_until(stored, now=None):
    """6.12.1: end of the running shadow measurement (epoch seconds), or None.

    Off once its time is over, without an end time (a shadow set before 6.12.1), beside
    FaceID's own wake-up, or when the end lies further ahead than its duration (clock change)."""
    stored = stored if isinstance(stored, dict) else {}
    until, hours = stored.get("native_shadow_until"), stored.get("native_shadow_hours")
    now = time.time() if now is None else now
    if (stored.get("native_shadow") is not True or stored.get("event_source") == "native"
            or type(until) not in (int, float) or type(hours) is not int or hours not in SHADOW_HOURS
            or not now < until <= now + hours * 3600 + 60):
        return None
    return float(until)


def native_settings(stored, now=None):
    """Validated wake-up fields; Frigate wake-up and no shadow unless stored."""
    stored = stored if isinstance(stored, dict) else {}
    source = stored.get("event_source")
    fps = stored.get("trigger_fps")
    until = shadow_until(stored, now)
    return {"event_source": source if source in EVENT_SOURCES else "frigate",
            "native_shadow": until is not None,
            "native_shadow_until": until,
            "native_shadow_hours": stored["native_shadow_hours"] if until is not None else None,
            "trigger_fps": float(fps) if type(fps) in (int, float) and 1 <= fps <= 8 else TRIGGER_FPS,
            "rewake_seconds": _stored_seconds(stored.get("rewake_seconds"), 0., 0., 30.),
            "direct_camera": stored.get(DIRECT_KEY) is True}


def decode_override(stored):
    """6.9.0 per-camera stream decode (gpu, width, step), or None for the global options."""
    stored = stored if isinstance(stored, dict) else {}
    gpu, width, step = (stored.get(key) for key in DECODE_KEYS)
    if (type(gpu) is bool and type(width) is int and type(step) is int
            and (width == 0 or 320 <= width <= 4096) and 1 <= step <= 10):
        return gpu, width, step
    return None


def profile_capture_fields(profile):
    """Credential-free configuration facts for passive diagnostic comparison."""
    profile = profile if isinstance(profile, dict) else {}
    source = profile.get('observation_source', 'snapshots')
    mode = profile.get('recognition_mode', 'event')
    fields = {
        'source': source if source in ('snapshots', 'frigate_restream', 'direct_rtsp') else 'invalid',
        'trust': profile.get('trust_local_video_network') is True,
        'enabled': bool(profile.get('enabled', True)),
        'recognition_mode': mode if isinstance(mode, str) and mode in RECOGNITION_MODES else 'invalid',
        'fast_recognition': bool(profile.get('fast_recognition', False)),
        'high_resolution': bool(profile.get('high_resolution', False)),
        'direct_rtsp_configured': bool(profile.get('direct_rtsp_configured', False)),
    }
    fields['profile_revision'] = hashlib.sha256(
        json.dumps(fields, sort_keys=True).encode()).hexdigest()[:16]
    return fields


def _stored_seconds(value, default: float, minimum: float, maximum: float) -> float:
    try:
        seconds = float(value)
        return seconds if minimum <= seconds <= maximum else default
    except (TypeError, ValueError):
        return default


def _stored_mode(stored):
    return stored.get("mode", "intercom" if stored.get("role") == "intercom" else "standard")


def _validate_role(role):
    role = str(role)
    if role not in ROLES:
        raise ValueError("unknown camera role")
    return role


class CameraProfiles:
    def __init__(self, path: Path, default_min_face_px: int = 48):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.default_min_face_px = int(default_min_face_px)
        self._lock = threading.RLock()
        self._last_read_status = {'status': 'not_read', 'fallback_used': False}

    def _read(self) -> dict:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            valid = isinstance(value, dict)
            self._last_read_status = {'status': 'ok' if valid else 'invalid_shape',
                                      'fallback_used': not valid}
            return value if valid else {}
        except (OSError, json.JSONDecodeError) as exc:
            self._last_read_status = {
                'status': ('missing' if isinstance(exc, FileNotFoundError)
                           else 'invalid_json' if isinstance(exc, json.JSONDecodeError)
                           else 'unreadable'), 'fallback_used': True,
            }
            return {}

    def read_status(self):
        """Last existing read's outcome; no extra I/O or change to fallback policy."""
        with self._lock:
            return dict(self._last_read_status)

    def all(self) -> dict:
        with self._lock:
            return {name: {**{k:v for k,v in value.items() if k != 'direct_rtsp_url'},
                           'direct_rtsp_configured': bool(value.get('direct_rtsp_url'))}
                    for name,value in self._read().items() if isinstance(value,dict)}

    def get(self, camera: str) -> dict:
        with self._lock:
            stored = self._read().get(camera)
        return self._profile(camera, stored if isinstance(stored, dict) else {})

    def _profile(self, camera, stored):
        mode = _stored_mode(stored)
        recognition_mode = stored.get("recognition_mode", "event")
        if stored.get("observation_source", "snapshots") != "snapshots":
            recognition_mode = "event"
        return {
            "camera": camera,
            "observation_source": stored.get('observation_source','snapshots'),
            "trust_local_video_network": stored.get('trust_local_video_network',False) is True,
            "direct_rtsp_configured": bool(stored.get('direct_rtsp_url')),
            "enabled": bool(stored.get("enabled", True)),
            "min_face_px": int(stored.get("min_face_px", self.default_min_face_px)),
            "role": stored.get("role", "observation"),
            "mode": mode if mode in MODES else "standard",
            "night_min_face_px": int(stored.get("night_min_face_px", stored.get("min_face_px", self.default_min_face_px))),
            "burst_frames": int(stored.get("burst_frames", 8)),
            "high_resolution": bool(stored.get("high_resolution", mode == "intercom")),
            "fast_recognition": bool(stored.get("fast_recognition", False)),
            "recognition_mode": recognition_mode if isinstance(recognition_mode, str) and recognition_mode in RECOGNITION_MODES else "event",
            "recognition_interval_seconds": _stored_seconds(stored.get("recognition_interval_seconds"), .5, .25, 5),
            "recognition_rearm_seconds": _stored_seconds(stored.get("recognition_rearm_seconds"), 2., 1, 30),
            "critical": bool(stored.get("critical", False)),
            "require_second_factor": bool(stored.get("require_second_factor", mode == "intercom")),
            "liveness_mode": stored.get(
                "liveness_mode", "required" if mode == "intercom" else "advisory"
            ),
            "roi": stored.get("roi") if isinstance(stored.get("roi"), list) else [0.0, 0.0, 1.0, 1.0],
            "decode": (dict(zip(DECODE_KEYS, decode)) if (decode := decode_override(stored)) else None),
            "restream_alias": stored.get(RESTREAM_KEY) if valid_alias(stored.get(RESTREAM_KEY)) else None,
            "keep_open": stored.get(KEEP_KEY) is True,
            **native_settings(stored),
        }

    def set_role(self, camera: str, role: str) -> dict:
        camera = str(camera).strip()
        if not camera:
            raise ValueError("camera is required")
        role = _validate_role(role)
        with self._lock:
            try:
                profiles = self._read()
            except UnicodeDecodeError as exc:
                raise OSError("Cannot read existing camera profiles") from exc
            if self._last_read_status['status'] not in ('ok', 'missing'):
                raise OSError("Cannot read existing camera profiles")
            stored = profiles.setdefault(camera, {})
            if not isinstance(stored, dict):
                raise ValueError("invalid camera profile")
            mode = _stored_mode(stored)
            stored["role"] = role
            if _stored_mode(stored) != mode:
                # A legacy profile can derive its mode and protection settings
                # from the old role. Keep that effective mode on a role-only save.
                stored["mode"] = mode
            self._write(profiles)
            return self.get(camera)

    def update(
        self, camera: str, *, min_face_px: int, role: str,
        mode: str = "standard", night_min_face_px: int | None = None,
        burst_frames: int = 8, high_resolution: bool = False,
        require_second_factor: bool = True, liveness_mode: str | None = None,
        roi: list | None = None, enabled: bool | None = None,
        fast_recognition: bool | None = None,
        critical: bool | None = None,
        recognition_mode: str | None = None,
        recognition_interval_seconds: float | None = None,
        recognition_rearm_seconds: float | None = None,
        observation_source: str | None = None,
        trust_local_video_network: bool | None = None,
        direct_rtsp_url: str | None = None,
        clear_direct_rtsp: bool = False,
    ) -> dict:
        camera = str(camera).strip()
        if not camera:
            raise ValueError("camera is required")
        if observation_source is not None and observation_source not in ('snapshots','frigate_restream','direct_rtsp'):
            raise ValueError('Invalid observation source')
        if trust_local_video_network is not None and type(trust_local_video_network) is not bool:
            raise ValueError('Local video trust must be boolean')
        if type(clear_direct_rtsp) is not bool:
            raise ValueError('Clear RTSP must be boolean')
        if direct_rtsp_url is not None:
            from .acquisition_diagnostics import validate_direct
            try: direct_rtsp_url=validate_direct(direct_rtsp_url)
            except ValueError: raise ValueError('Invalid private camera RTSP address') from None
        if clear_direct_rtsp and direct_rtsp_url is not None:
            raise ValueError('Cannot set and clear RTSP together')
        min_face_px = int(min_face_px)
        if not 24 <= min_face_px <= 320:
            raise ValueError("min_face_px must be between 24 and 320")
        role = _validate_role(role)
        mode = str(mode)
        if mode not in MODES:
            raise ValueError("unknown camera mode")
        if recognition_mode is not None and (not isinstance(recognition_mode, str) or recognition_mode not in RECOGNITION_MODES):
            raise ValueError("unknown recognition mode")
        if recognition_interval_seconds is not None:
            recognition_interval_seconds = float(recognition_interval_seconds)
            if not .25 <= recognition_interval_seconds <= 5:
                raise ValueError("recognition_interval_seconds must be between 0.25 and 5")
        if recognition_rearm_seconds is not None:
            recognition_rearm_seconds = float(recognition_rearm_seconds)
            if not 1 <= recognition_rearm_seconds <= 30:
                raise ValueError("recognition_rearm_seconds must be between 1 and 30")
        liveness_mode = str(liveness_mode or ("required" if mode == "intercom" else "advisory"))
        if liveness_mode not in LIVENESS_MODES:
            raise ValueError("unknown liveness mode")
        night_min_face_px = int(night_min_face_px or min_face_px)
        if not 24 <= night_min_face_px <= 320:
            raise ValueError("night_min_face_px must be between 24 and 320")
        burst_frames = max(3, min(int(burst_frames), 30))
        roi = roi if isinstance(roi, list) and len(roi) == 4 else [0.0, 0.0, 1.0, 1.0]
        roi = [max(0.0, min(float(value), 1.0)) for value in roi]
        if roi[2] <= roi[0] or roi[3] <= roi[1]:
            raise ValueError("roi must describe a non-empty normalized rectangle")
        with self._lock:
            profiles = self._read()
            stored = profiles.get(camera) or {}
            saved_recognition_mode = stored.get("recognition_mode", "event")
            if not isinstance(saved_recognition_mode, str) or saved_recognition_mode not in RECOGNITION_MODES:
                saved_recognition_mode = "event"
            source=stored.get('observation_source','snapshots') if observation_source is None else observation_source
            direct=stored.get('direct_rtsp_url','') if direct_rtsp_url is None else direct_rtsp_url
            if clear_direct_rtsp: direct=''
            if source=='direct_rtsp' and not direct:
                raise ValueError('Configure a direct RTSP address or choose another source')
            profiles[camera] = {
                'observation_source':source,
                'trust_local_video_network':stored.get('trust_local_video_network',False) if trust_local_video_network is None else trust_local_video_network,
                'direct_rtsp_url':direct,
                "enabled": bool(stored.get("enabled", True) if enabled is None else enabled),
                "min_face_px": min_face_px, "role": role, "mode": mode,
                "night_min_face_px": night_min_face_px,
                "burst_frames": burst_frames,
                "high_resolution": bool(high_resolution),
                "fast_recognition": bool(stored.get("fast_recognition", False) if fast_recognition is None else fast_recognition),
                "recognition_mode": "event" if source != "snapshots" else (saved_recognition_mode if recognition_mode is None else recognition_mode),
                "recognition_interval_seconds": _stored_seconds(stored.get("recognition_interval_seconds"), .5, .25, 5) if recognition_interval_seconds is None else recognition_interval_seconds,
                "recognition_rearm_seconds": _stored_seconds(stored.get("recognition_rearm_seconds"), 2., 1, 30) if recognition_rearm_seconds is None else recognition_rearm_seconds,
                "critical": bool(stored.get("critical", False) if critical is None else critical),
                "require_second_factor": bool(require_second_factor),
                "liveness_mode": liveness_mode,
                "roi": roi,
            }
            # Setup-owned stream decode and wake-up survive a camera studio save.
            profiles[camera].update({key: stored[key] for key in (*DECODE_KEYS, RESTREAM_KEY, KEEP_KEY, *NATIVE_KEYS, *SHADOW_KEYS, DIRECT_KEY)
                                     if key in stored})
            self._write(profiles)
        return self.get(camera)

    def _write(self, profiles):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(profiles, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(self.path)

    @staticmethod
    def _admit_native(profiles, camera):
        configured = {name for name, value in profiles.items() if isinstance(value, dict)
                      and (value.get("event_source") == "native" or shadow_until(value) is not None)}
        if camera not in configured and len(configured) >= MAX_NATIVE_CAMERAS:
            raise ValueError(f"Up to {MAX_NATIVE_CAMERAS} cameras can use native or shadow wake-up; release a slot first")

    def set_wakeup(self, camera: str, *, event_source=None, native_shadow=None, trigger_fps=None, rewake_seconds=None, shadow_hours=None) -> dict:
        """6.10.0: what wakes FaceID for one camera (Frigate, or FaceID's own detector), and shadow."""
        if event_source is not None and event_source not in EVENT_SOURCES:
            raise ValueError("unknown wake-up source")
        if rewake_seconds is not None and (type(rewake_seconds) not in (int, float) or not 0 <= rewake_seconds <= 30):
            raise ValueError("re-wake delay must be between 0 and 30 seconds")
        if native_shadow is not None and type(native_shadow) is not bool:
            raise ValueError("shadow must be true or false")
        if trigger_fps is not None and (type(trigger_fps) not in (int, float) or not 1 <= trigger_fps <= 8):
            raise ValueError("trigger rate must be between 1 and 8 per second")
        if shadow_hours is not None and (type(shadow_hours) is not int or shadow_hours not in SHADOW_HOURS):
            raise ValueError("a shadow measurement runs for 1 or 24 hours")
        with self._lock:
            profiles = self._read()
            stored = profiles.get(camera)
            if not isinstance(stored, dict):
                raise LookupError("unknown camera")
            wants_native = ((event_source or stored.get("event_source")) == "native"
                            or (shadow_until(stored) is not None if native_shadow is None else native_shadow))
            if wants_native:
                self._admit_native(profiles, camera)
            if wants_native and stored.get("observation_source", "snapshots") == "snapshots":
                raise ValueError("FaceID wake-up needs a stream source (Frigate restream or direct RTSP)")
            if event_source == "frigate" and stored.get(DIRECT_KEY):
                raise ValueError("a FaceID-only camera has no Frigate events")
            changes = {"event_source": event_source, "native_shadow": native_shadow, "trigger_fps": trigger_fps,
                       "rewake_seconds": rewake_seconds}
            stored.update({key: value for key, value in changes.items() if value is not None})
            if stored.get("event_source") == "native":
                stored["native_shadow"] = False   # shadow only watches next to Frigate's wake-up
            if native_shadow is True and stored.get("native_shadow") is True:
                hours = shadow_hours or 1      # 6.12.1: an absolute end, so it survives restarts
                stored["native_shadow_until"] = round(time.time() + hours * 3600, 1)
                stored["native_shadow_hours"] = hours
            if stored.get("native_shadow") is not True:
                for key in SHADOW_KEYS:
                    stored.pop(key, None)
            for key, default in (("event_source", "frigate"), ("native_shadow", False)):
                if stored.get(key) == default:
                    stored.pop(key)            # back to the default: the file is as before
            self._write(profiles)
        return self.get(camera)

    def expire_shadows(self, *, now=None, busy=()) -> list:
        """6.12.1: remove shadow measurements whose time is over, and any set before 6.12.1
        (no end time). Only the shadow keys change. A camera with a running session (`busy`)
        is left for the next pass, so expiry never invalidates a recognition in progress; its
        shadow already counts as off (see shadow_until)."""
        now = time.time() if now is None else now
        ended = []
        with self._lock:
            profiles = self._read()
            for camera, stored in profiles.items():
                if not isinstance(stored, dict) or camera in busy:
                    continue
                shadow = stored.get("native_shadow") is True
                if (shadow and shadow_until(stored, now) is None) or (
                        not shadow and any(key in stored for key in SHADOW_KEYS)):
                    for key in ("native_shadow", *SHADOW_KEYS):
                        stored.pop(key, None)
                    ended.append(camera)
            if ended:
                self._write(profiles)
        return ended

    def add_direct_camera(self, camera: str, url: str) -> dict:
        """6.10.0: a camera or NVR channel used by FaceID only (not in Frigate): direct main
        stream, FaceID's own wake-up. The address keeps its login and is never returned."""
        from .acquisition_diagnostics import validate_direct
        camera = str(camera).strip()
        if not valid_alias(camera):
            raise ValueError("camera name: letters, digits, '_', '-' or '.' only")
        try:
            url = validate_direct(url)
        except ValueError:
            raise ValueError("Invalid private camera RTSP address") from None
        with self._lock:
            profiles = self._read()
            stored = profiles.get(camera) if isinstance(profiles.get(camera), dict) else {}
            if stored and not stored.get(DIRECT_KEY):
                raise ValueError("a camera with this name already exists")
            self._admit_native(profiles, camera)
            stored.update({"observation_source": "direct_rtsp", "direct_rtsp_url": url,
                           "trust_local_video_network": True, "enabled": stored.get("enabled", True),
                           "event_source": "native", DIRECT_KEY: True})
            stored.pop("native_shadow", None)
            for key in SHADOW_KEYS:stored.pop(key, None)
            profiles[camera] = stored
            self._write(profiles)
        return self.get(camera)

    def remove_direct_camera(self, camera: str) -> None:
        """Delete a FaceID-only camera and its stored address. Frigate cameras are never removed here."""
        with self._lock:
            profiles = self._read()
            if not (profiles.get(camera) or {}).get(DIRECT_KEY):
                raise LookupError("not a FaceID-only camera")
            del profiles[camera]
            self._write(profiles)

    def direct_cameras(self, *, require_readable=False) -> list:
        with self._lock:
            profiles = self._read()
            if require_readable and self._last_read_status['fallback_used']:
                raise OSError('Camera profiles unavailable')
            return sorted(name for name, value in profiles.items()
                          if isinstance(value, dict) and value.get(DIRECT_KEY) is True)

    def decode_map(self):
        """Camera -> (gpu, width, step) for cameras with a valid per-camera decode."""
        with self._lock:
            return {name: decode for name, value in self._read().items()
                    if (decode := decode_override(value)) is not None}

    def restream_map(self):
        """6.9.8: camera -> go2rtc restream chosen in setup (cameras without a choice are absent)."""
        with self._lock:
            return {name: value[RESTREAM_KEY] for name, value in self._read().items()
                    if isinstance(value, dict) and valid_alias(value.get(RESTREAM_KEY))}

    def keep_open_cameras(self):
        """6.9.9: cameras whose video stays connected between events."""
        with self._lock:
            return sorted(name for name, value in self._read().items()
                          if isinstance(value, dict) and value.get(KEEP_KEY) is True)

    def set_keep_open(self, camera: str, keep: bool) -> dict:
        """6.9.9 keep-open switch; off removes the key, so the file is as before."""
        camera = str(camera).strip()
        if not camera or type(keep) is not bool:
            raise ValueError("camera and a true/false value are required")
        with self._lock:
            profiles = self._read()
            stored = profiles.get(camera)
            entry = dict(stored) if isinstance(stored, dict) else {}
            entry.pop(KEEP_KEY, None)
            if keep:
                entry[KEEP_KEY] = True
            profiles[camera] = entry
            self._write(profiles)
        return self.get(camera)

    def observation_config(self, camera):
        """Internal only: never return this credential-bearing record from an API."""
        with self._lock:
            # Resolve the profile and revision from the same fresh read.
            stored=self._read().get(camera) or {}
            profile=self._profile(camera, stored)
            revision=hashlib.sha256(json.dumps(stored,sort_keys=True).encode()).hexdigest()
            return profile, stored.get('direct_rtsp_url',''), revision

    def set_enabled(self, camera: str, enabled: bool) -> dict:
        """Persist the automatic-processing switch without changing tuning."""
        camera = str(camera).strip()
        if not camera:
            raise ValueError("camera is required")
        with self._lock:
            profiles = self._read()
            stored = profiles.get(camera)
            profiles[camera] = dict(stored) if isinstance(stored, dict) else {}
            profiles[camera]["enabled"] = bool(enabled)
            self._write(profiles)
        return self.get(camera)
