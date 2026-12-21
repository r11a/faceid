"""Standalone administrator control of the local Frigate recorder."""
import json
import logging
import socket
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from . import edition
from .access1_admin import require_setup_admin

log = logging.getLogger("faceid.recorder")
CONTROL_SOCKET = "/run/faceid-recorder/control.sock"


class RecorderAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["start", "stop", "external", "frigate"]


class RecorderCap(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["cap"]
    cap_gb: int = Field(strict=True, ge=1, le=100000)


class RecorderOriginalRemoval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["remove_original"]
    playback_verified: bool = Field(strict=True)


def control(action: str) -> dict:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(8)
            client.connect(CONTROL_SOCKET)
            client.sendall(action.encode("ascii") + b"\n")
            with client.makefile("rb") as reader:
                line = reader.readline(8193)
        if len(line) > 8192 or not line.endswith(b"\n"):
            raise ValueError("incomplete reply")
        state = json.loads(line)
        if not isinstance(state, dict):
            raise ValueError("invalid reply")
        if state.get("error"):
            raise HTTPException(503 if state["error"] == "recorder_unavailable" else 409, state["error"])
        if state.get("mode") not in ("frigate", "external") or not isinstance(state.get("running"), bool):
            raise ValueError("invalid recorder status")
        return state
    except (OSError, ValueError):
        raise HTTPException(503, "Recorder control unavailable") from None


def register(app: FastAPI):
    if not edition.standalone():
        return

    @app.get("/api/recorder", dependencies=[Depends(require_setup_admin)])
    def recorder_status(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return control("status")

    @app.post("/api/recorder")
    def recorder_action(body: RecorderAction | RecorderCap | RecorderOriginalRemoval, admin: str = Depends(require_setup_admin)):
        if isinstance(body, RecorderOriginalRemoval) and not body.playback_verified:
            raise HTTPException(422, "Confirm playback before removing the original media")
        command = f"cap {body.cap_gb}" if isinstance(body, RecorderCap) else body.action
        state = control(command)
        log.info("Recorder request %s accepted for %s", command, admin)
        return state
