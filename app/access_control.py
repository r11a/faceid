"""FaceID role assignments for verified Home Assistant ingress users."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictBool

from . import edition
from .access1_admin import ha_accounts, ingress_user_id, require_setup_admin


ROLE_TABS = {
    "admin": ["*"],
    "operator": ["dashboard", "users", "guests", "site-map", "unknowns", "visits", "intercom", "liveness",
                 "automations", "activity", "calibration", "privacy", "health-center"],
    "viewer": ["dashboard", "site-map", "visits", "liveness", "activity"],
}

# Only routes used by these workspaces. Future API and media routes are private by default.
VIEW_READ = re.compile(
    r"/api/(?:dashboard|updates|health|site-map|visits|liveness|cameras/studio|activity|daily-summary|"
    r"activity/[^/]+/(?:image|clip(?:/status)?)|audit/[^/]+|faces/(?:timeline|images/[^/]+))")
OPERATOR_READ = re.compile(
    r"/api/(?:users|persons(?:/[^/]+/profile)?|unknowns(?:/policy)?|ignored|guests|intercom|"
    r"alerts|privacy|calibration|cameras/studio|cameras/[^/]+/(?:frame|analyze)|"
    r"intercom/[^/]+/capture/preview|faces/(?:index|event/[^/]+(?:/references)?)|activity/[^/]+/references|"
    r"automations|search|gallery-coach|audit)")
OPERATOR_WRITE = re.compile(
    r"/api/(?:persons(?:/[^/]+(?:/(?:policy|favorite|photos|ignore|faces/[^/]+(?:/unassign)?|trimmed/(?:clear|[^/]+(?:/restore)?)))?)?|"
    r"unknowns/(?:assign|resolve|maintenance|auto_assign|ignore|discard)|ignored/(?:assign|restore|delete|move)|"
    r"audit/[^/]+/(?:ground-truth|undo)|intercom/[^/]+/capture|guests(?:/[^/]+(?:/revoke)?)?|site-map|faces/(?:search|enroll))")
GALLERY_MEDIA = re.compile(r"/media/(?:persons|unknowns|ignored|guests)/(?:[^/]+/)*[^/]+\.jpe?g", re.I)


class PolicyUnavailable(OSError):
    pass


class AccountDirectory:
    """One bounded refresh per cache period, shared by HTTP and registration workers."""
    def __init__(self):
        self._lock = threading.Lock()
        self._until = 0.0
        self._accounts = None

    def get(self):
        with self._lock:
            if time.monotonic() >= self._until:
                try:
                    async def fetch():
                        return await asyncio.wait_for(ha_accounts(), timeout=5)
                    self._accounts = asyncio.run(fetch())
                except Exception:
                    self._accounts = None
                self._until = time.monotonic() + (15 if self._accounts is not None else 3)
            if self._accounts is None:
                raise PolicyUnavailable("Home Assistant account verification unavailable")
            return self._accounts


class AccessControl:
    def __init__(self, path: Path, *, enabled: bool = False, guests=None):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._default_enabled = bool(enabled)
        self._lock = threading.RLock()
        self.accounts = AccountDirectory()
        self.guests = guests
        self._cache_key = None
        self._cached_state = None
        self._file_seen = False

    def _read(self):
        try:
            stat = self.path.stat()
            key = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if key == self._cache_key:
                return self._cached_state
            self._file_seen = True
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if self._file_seen:
                raise PolicyUnavailable("FaceID permissions file is missing") from None
            return {}
        except (OSError, ValueError) as error:
            raise PolicyUnavailable("Cannot read FaceID permissions") from error
        if (not isinstance(value, dict)
                or set(value) - {"enabled", "assignments", "registrations", "temporary_assignments"}
                or ("enabled" not in value and set(value) != {"assignments"})
                or type(value.get("enabled", False)) is not bool
                or not isinstance(value.get("assignments", {}), dict)
                or not isinstance(value.get("registrations", {}), dict)
                or not isinstance(value.get("temporary_assignments", {}), dict)
                or any(not isinstance(leases,dict) or any(not isinstance(lease,dict) for lease in leases.values())
                       for leases in value.get("temporary_assignments", {}).values())
                or any(not isinstance(role,str) or role not in ROLE_TABS
                       for role in value.get("assignments", {}).values())):
            raise PolicyUnavailable("Invalid FaceID permissions")
        self._cached_state, self._cache_key = value, key
        return value

    def _write(self, value):
        value = {"enabled": self._default_enabled, **value}
        temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            self._cache_key = None
            self._file_seen = True
        finally:
            temporary.unlink(missing_ok=True)

    def policy(self, *, assignments=False):
        with self._lock:
            state = self._read()
            result = {"enabled": state.get("enabled", self._default_enabled),
                      "roles": {role: {"tabs":tabs} for role,tabs in ROLE_TABS.items()}}
            if assignments:
                result["assignments"] = dict(state.get("assignments", {}))
                result["temporary_assignments"] = state.get("temporary_assignments", {})
            return result

    def set_enabled(self, enabled):
        with self._lock:
            state = self._read()
            if state.get("enabled", self._default_enabled) != enabled:
                self._write({**state, "enabled":enabled})
            return self.policy(assignments=True)

    def session(self, user_id):
        try:
            with self._lock:
                state = self._read()
            enforced = state.get("enabled", self._default_enabled)
        except PolicyUnavailable:
            state, enforced = {}, True
        if not enforced:
            return {"id":user_id or "local", "name":"Home Assistant", "role":"admin", "tabs":["*"], "enforced":False}
        if not user_id:
            raise PermissionError("Open FaceID through Home Assistant ingress")
        user = self.accounts.get().get(user_id)
        if user is None:
            raise PermissionError("Active Home Assistant account required")
        role = "admin" if user["is_admin"] else state.get("assignments", {}).get(user_id, "unassigned")
        if role == "admin" and not user["is_admin"]:
            role = "unassigned"
        if role not in ("admin","operator") and self.guests is not None:
            now = time.time()
            for lease in state.get("temporary_assignments", {}).get(user_id, {}).values():
                start, end = lease.get("valid_from"), lease.get("valid_until")
                if type(start) not in (float,int) or type(end) not in (float,int) or not start <= now < end:
                    continue
                window = self.guests.permission_window(lease.get("guest_id"), now)
                if window and window["state"] == "active" and lease.get("role") in ("viewer","operator"):
                    if role == "unassigned" or lease["role"] == "operator":
                        role = lease["role"]
        return {"id":user_id, "name":user["name"], "role":role, "tabs":ROLE_TABS.get(role, []), "enforced":True}

    @staticmethod
    def allowed(session, *, path, method):
        if not session["enforced"] or session["role"] == "admin":
            return True
        if method in ("GET", "HEAD"):
            if path in ("/", "/api/session") or re.fullmatch(r"/(?:ui-[\w.-]+|assets/[\w.-]+)", path):
                return True
            if session["role"] in ("viewer","operator") and VIEW_READ.fullmatch(path):
                return True
            return session["role"] == "operator" and (OPERATOR_READ.fullmatch(path) or GALLERY_MEDIA.fullmatch(path))
        return session["role"] == "operator" and method in ("POST","PATCH","DELETE","PUT") and OPERATOR_WRITE.fullmatch(path)

    def assign(self, user_id, role, *, registration=None, binding=None, window=None):
        if not isinstance(user_id, str) or not re.fullmatch("[0-9a-f]{32}", user_id):
            raise ValueError("invalid_user_id")
        if role is not None and (not isinstance(role,str) or role not in ROLE_TABS):
            raise ValueError("invalid_role")
        user = self.accounts.get().get(user_id)
        if role is not None and user is None:
            raise ValueError("account_unavailable")
        if role == "admin" and not user["is_admin"]:
            raise ValueError("ha_administrator_required")
        if role in ("viewer", "operator") and user["is_admin"]:
            raise ValueError("ha_administrator_retains_admin")
        lease = None
        if binding and binding[0] == "guest":
            authoritative = self.guests.permission_window(binding[1],time.time()) if self.guests is not None else None
            if not authoritative or authoritative["state"] not in ("active","future"):
                raise ValueError("guest_ineligible")
            if window != [authoritative["valid_from"],authoritative["valid_until"]]:
                raise ValueError("guest_window_changed")
            lease = {"guest_id":binding[1], "role":role, "valid_from":window[0], "valid_until":window[1]}
        with self._lock:
            state = dict(self._read())
            grants = state["assignments"] = dict(state.get("assignments", {}))
            temporary = state["temporary_assignments"] = dict(state.get("temporary_assignments", {}))
            if registration is not None:
                if not state.get("enabled", self._default_enabled):
                    return {"state":"pending","reason":"policy_disabled"}
                receipts = state["registrations"] = dict(state.get("registrations", {}))
                digest = hashlib.sha256(json.dumps([binding,user_id,role,window], separators=(",",":")).encode()).hexdigest()
                if registration in receipts:
                    if receipts[registration] != digest:
                        return {"state":"failed","reason":"registration_conflict"}
                    unchanged = (temporary.get(user_id,{}).get(registration) == lease
                                 if lease else grants.get(user_id) == role)
                    if not unchanged:
                        return {"state":"failed","reason":"assignment_changed"}
                    return {"state":"applied","reason":"role_assigned"}
                receipts[registration] = digest
            else:
                temporary.pop(user_id, None)
            if lease:
                temporary[user_id] = {**temporary.get(user_id, {}), registration:lease}
            elif role is None:
                grants.pop(user_id,None)
            else:
                grants[user_id] = role
            self._write(state)
            return {"state":"applied","reason":"role_assigned"}


class PolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


class AssignmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str
    role: str | None


def register(app, processor):
    if edition.standalone():
        # Access1 sign-in (standalone_auth) admits administrators only; HA-account roles
        # need Home Assistant ingress users, so neither the guard nor its routes exist here.
        @app.get("/api/session")
        def standalone_session(request: Request):
            user = (request.scope.get("state") or {}).get("access1_user") or {}
            name = user.get("username") or "Access1"
            return {"id":"access1:" + name, "name":name, "role":"admin", "tabs":["*"], "enforced":False,
                    "edition":"standalone", "build":edition.build(),
                    "recorder":"external" if edition.external_recorder() else "frigate"}
        return
    service = getattr(processor,"access_control",None)

    if service is not None:
        @app.middleware("http")
        async def role_guard(request, call_next):
            from .bot_api import WEBHOOK_PATH
            if request.url.path == WEBHOOK_PATH:
                return await call_next(request)
            try:
                session = await asyncio.to_thread(service.session, ingress_user_id(request))
                if not service.allowed(session, path=request.url.path, method=request.method):
                    raise PermissionError("Your FaceID role does not allow this action")
            except PermissionError as error:
                return JSONResponse({"detail":str(error)}, status_code=403)
            except OSError:
                return JSONResponse({"detail":"Role verification unavailable"}, status_code=503)
            request.state.faceid_session = session
            response = await call_next(request)
            if session["enforced"] and request.url.path.startswith(("/api/", "/media/")):
                response.headers["Cache-Control"] = "private, no-store"
            return response

    @app.get("/api/session")
    def session(request: Request):
        return getattr(request.state, "faceid_session", {"id":"local","name":"Home Assistant",
                                                        "role":"admin","tabs":["*"],"enforced":False})

    def store():
        if service is None:
            raise HTTPException(503, "Role service unavailable")
        return service

    def result(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        except OSError:
            raise HTTPException(503, "Permissions unavailable; existing assignments were retained") from None

    admin = [Depends(require_setup_admin)]
    @app.get("/api/access/policy", dependencies=admin)
    def policy():
        return result(store().policy,assignments=True)

    @app.post("/api/access/policy", dependencies=admin)
    def update(body: PolicyBody):
        return result(store().set_enabled,body.enabled)

    @app.get("/api/access/users", dependencies=admin)
    def users():
        accounts = result(store().accounts.get)
        return {"users":sorted(accounts.values(),key=lambda row:(row["name"].casefold(),row["id"]))}

    @app.post("/api/access/assignments", dependencies=admin)
    def assign(body: AssignmentBody):
        result(store().assign,body.user_id,body.role)
        return result(store().policy,assignments=True)
