from types import SimpleNamespace
import time
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.access_control import AccessControl, register
from app.registration_permissions import RegistrationPermissions
from test_bot_enrollment import message, service as bot_service


ADMIN = "a" * 32
USER = "b" * 32
OTHER = "c" * 32


@pytest.fixture
def system(tmp_path):
    accounts = {ADMIN: {"id":ADMIN,"name":"Admin","is_admin":True},
                USER: {"id":USER,"name":"Viewer","is_admin":False},
                OTHER: {"id":OTHER,"name":"Other","is_admin":False}}
    access = AccessControl(tmp_path / "roles.json")
    processor = SimpleNamespace(access_control=access)
    app = FastAPI()
    register(app, processor)
    for path in ("/api/dashboard","/api/persons","/api/settings","/media/unknowns/1.jpg"):
        app.add_api_route(path, lambda: {"ok":True}, methods=["GET","POST"])
    with patch("app.access_control.ha_accounts", AsyncMock(return_value=accounts)), \
            patch("app.access1_admin.administrator", AsyncMock(side_effect=lambda user: user == ADMIN)):
        yield access, processor, app


def client(app, user, peer="172.30.32.2"):
    return TestClient(app, client=(peer, 50000), headers={"X-Remote-User-Id":user,
                      "X-Ingress-Path":"/api/hassio_ingress/test","X-FaceID-Setup":"1"})


def test_policy_peer_identity_reads_and_mutations(system):
    access, processor, app = system
    admin, viewer = client(app, ADMIN), client(app, USER)
    assert viewer.get("/api/dashboard").status_code == 200
    assert viewer.post("/api/access/policy", json={"enabled":True}).status_code == 403
    assert admin.post("/api/access/policy", json={"enabled":True}).status_code == 200
    assert client(app, ADMIN, "127.0.0.1").get("/api/dashboard", headers={"X-Forwarded-For":"172.30.32.2"}).status_code == 403
    assert viewer.get("/api/session").json()["role"] == "unassigned"
    assert viewer.get("/api/dashboard").status_code == 403
    assert admin.post("/api/access/assignments", json={"user_id":USER,"role":"viewer"}).status_code == 200
    assert viewer.get("/api/dashboard").status_code == 200
    assert viewer.get("/api/settings").status_code == 403
    assert viewer.get("/media/unknowns/1.jpg").status_code == 403
    assert viewer.post("/api/persons", json={}).status_code == 403
    assert admin.post("/api/access/assignments", json={"user_id":USER,"role":"operator"}).status_code == 200
    assert viewer.post("/api/persons", json={}).status_code == 200
    assert admin.post("/api/access/assignments", json={"user_id":USER,"role":"admin"}).status_code == 400
    assert admin.post("/api/access/assignments", json={"user_id":ADMIN,"role":None}).status_code == 200
    assert admin.get("/api/session").json()["role"] == "admin"
    assert viewer.get("/api/access/users").status_code == 403


def test_registration_grant_independent_idempotent_and_file_safe(system):
    access, processor, app = system
    service = RegistrationPermissions(processor)
    request = {"ui":{"user_id":USER,"role":"viewer"},"access1":{"description":"request"}}
    apply = lambda: service.apply("enroll-1", "person", "alice", request)
    assert apply()["ui"]["state"] == "pending"
    client(app, ADMIN).post("/api/access/policy",json={"enabled":True}).raise_for_status()
    result = apply()
    assert result["ui"]["state"] == "applied" and result["access1"]["state"] == "pending"
    previous = access.path.read_bytes()
    assert apply() == result and access.path.read_bytes() == previous
    client(app, ADMIN).post("/api/access/assignments", json={"user_id":USER,"role":None}).raise_for_status()
    assert apply()["ui"]["state"] != "applied"
    assert client(app, USER).get("/api/dashboard").status_code == 403
    bad = {"ui":{"user_id":"d"*32,"role":"operator"}}
    assert service.apply("enroll-2","guest","guest",bad)["ui"]["state"] == "failed"
    access.path.write_bytes(b'{"assignments":')
    assert client(app, USER).get("/api/dashboard").status_code in (403,503)
    assert client(app, ADMIN).post("/api/access/policy",json={"enabled":False}).status_code == 503
    assert access.path.read_bytes() == b'{"assignments":'


@pytest.mark.parametrize("data", [b'{}', b'{"unknown":true}', b'{"registrations":{}}'])
def test_unrecognized_persisted_policy_denies_access_and_preserves_file(system, data):
    access, _, app = system
    access.path.write_bytes(data)
    assert client(app, USER).get("/api/dashboard").status_code == 403
    assert client(app, ADMIN).post("/api/access/policy", json={"enabled":False}).status_code == 503
    assert access.path.read_bytes() == data


def test_legacy_assignments_survive_explicit_enforcement(system):
    access, _, app = system
    access.path.write_text('{"assignments":{"' + USER + '":"viewer"}}', encoding="utf-8")
    assert access.policy()["enabled"] is False
    client(app, ADMIN).post("/api/access/policy", json={"enabled":True}).raise_for_status()
    assert client(app, USER).get("/api/session").json()["role"] == "viewer"


def test_confirmed_telegram_form_changes_the_existing_accounts_real_permissions(system, bot_service):
    _, processor, app = system
    client(app, ADMIN).post("/api/access/policy", json={"enabled":True}).raise_for_status()
    bot_service.processor.registration_permissions = RegistrationPermissions(processor)
    operator = client(app, USER)
    for answer in ("/start","person","Alice","-","-","-","-","Gate","Lobby access",USER,"operator"):
        message(bot_service, answer)
    message(bot_service, "", media="photo")
    message(bot_service, "המשך")
    assert operator.post("/api/persons", json={}).status_code == 403
    message(bot_service, "אישור")
    record = bot_service.registrations()[0]
    assert record["permissions"]["ui"]["state"] == "applied"
    assert record["permissions"]["access1"]["state"] == "pending"
    assert operator.post("/api/persons", json={}).status_code == 200
    assert operator.get("/api/settings").status_code == 403


def test_guest_role_expires_and_revoke_never_erases_original_role(system):
    access, processor, app = system
    admin = client(app, ADMIN)
    admin.post("/api/access/policy", json={"enabled":True}).raise_for_status()
    admin.post("/api/access/assignments", json={"user_id":USER,"role":"viewer"}).raise_for_status()
    now = time.time()
    guest_id = "1"*12
    meta = {"state":"active", "valid_from":now-30, "valid_until":now+90}
    access.guests = SimpleNamespace(permission_window=lambda guest, at: dict(meta) if guest == guest_id else None)
    grants = RegistrationPermissions(processor)
    requested = {"ui":{"role":"operator","user_id":USER,"valid_from":now-30,"valid_until":now+90}}
    apply = lambda: grants.apply("lease1","guest",guest_id,requested)["ui"]["state"]
    assert apply() == "applied"
    assert client(app, USER).get("/api/session").json()["role"] == "operator"
    with patch("app.access_control.time.time",return_value=now+91):
        assert client(app, USER).get("/api/session").json()["role"] == "viewer"
    meta["state"] = "revoked"
    assert client(app, USER).get("/api/session").json()["role"] == "viewer"
    meta["state"] = "active"
    admin.post("/api/access/assignments", json={"user_id":USER,"role":None}).raise_for_status()
    assert apply() == "failed"
    assert client(app, USER).get("/api/session").json()["role"] == "unassigned"


def test_confirmed_guest_form_grants_operator_only_during_the_stored_guest_window(system, bot_service):
    access, processor, app = system
    client(app, ADMIN).post("/api/access/policy", json={"enabled":True}).raise_for_status()
    access.guests = bot_service.processor.guest_access
    bot_service.processor.access_control = access
    bot_service.processor.registration_permissions = RegistrationPermissions(processor)
    started = time.time()
    bot_service.clock = lambda: started
    for answer in ("/start", "guest", "Visitor", "-", "-", "-", "-", "-", "1", "2", "Gate", "ללא", USER, "operator"):
        message(bot_service, answer)
    message(bot_service, "", media="photo")
    message(bot_service, "המשך")
    user = client(app, USER)
    assert user.post("/api/persons", json={}).status_code == 403
    message(bot_service, "אישור")
    record = bot_service.registrations()[0]
    ui = record["permissions"]["ui"]
    guest = access.guests.list()[0]
    assert guest["id"] == record["identity_id"]
    assert ui["state"] == "applied" and ui["valid_until"] == guest["valid_until"] == started + 3600
    assert user.post("/api/persons", json={}).status_code == 200
    with patch("app.access_control.time.time", return_value=guest["valid_until"]):
        assert user.post("/api/persons", json={}).status_code == 403
    access.guests.revoke(guest["id"])
    assert user.post("/api/persons", json={}).status_code == 403


def test_restart_and_authority_refresh_drop_disabled_ha_account(system):
    access, _, app = system
    access.set_enabled(True)
    access.assign(USER,"viewer")
    restarted = AccessControl(access.path)
    with patch("app.access_control.ha_accounts", AsyncMock(return_value={
            USER:{"id":USER,"name":"Member","is_admin":False}})) as fetch:
        assert restarted.session(USER)["role"] == "viewer"
        assert restarted.session(USER)["role"] == "viewer"
        assert fetch.await_count == 1
        fetch.return_value = {}
        with patch("app.access_control.time.monotonic", return_value=time.monotonic()+100):
            with pytest.raises(PermissionError):
                restarted.session(USER)
    access.path.unlink()
    assert client(app, USER).get("/api/dashboard").status_code == 403
