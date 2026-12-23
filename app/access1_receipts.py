"""Optional HA notifications for completed Access1 transactions. No switch commands."""
import hashlib
import http.client
import json
import logging
import os
import re
import time
from contextlib import nullcontext
from uuid import UUID

from . import edition
from .access1_sightings import door_event_id

log = logging.getLogger("faceid.access1")
READY = "faceid_access1_receipts_ready"
CONFIRMED = "faceid_access1_relay_confirmed"


def _post(kind, payload):
    # No redirects, proxy environment, configurable host, credentials in logs or retries.
    conn = http.client.HTTPConnection("supervisor", timeout=0.8)
    try:
        conn.request("POST", "/core/api/events/" + kind, json.dumps(payload), {
            "Authorization": "Bearer " + os.environ["SUPERVISOR_TOKEN"],
            "Content-Type": "application/json",
        })
        if conn.getresponse().status != 200:
            raise RuntimeError("HA rejected receipt")
    finally:
        conn.close()


def configured():
    scope = os.environ.get("FACEID_HA_RECEIPTS", "")
    if not scope or edition.standalone() or os.environ.get("FACEID_ADDON") != "1":
        return None
    camera, _, names = scope.partition(":")
    slugs = names.split(",")
    if (not os.environ.get("SUPERVISOR_TOKEN") or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", camera)
            or len(slugs) > 32 or len(set(slugs)) != len(slugs)
            or not all(re.fullmatch(r"[a-z0-9-]{1,100}", name) for name in slugs)):
        log.warning("HA receipts disabled: invalid scope or Supervisor unavailable")
        return None
    return Receipts(camera, tuple(slugs), each_grant=os.environ.get("FACEID_HA_EACH_GRANT") == "true")


class Receipts:
    def __init__(self, camera, slugs, *, each_grant=False):
        self.each_grant = each_grant
        self.camera, self.slugs = camera, slugs
        self.pins = None

    def _scope(self, service):
        # Exact, ordered membership. Replacing a person, controller or door changes the pin.
        if not service._may_ask() or not service._still_granted(self.camera):
            return None
        assignment = service.assignment(self.camera)
        if not assignment or not assignment[0] or not service._pairing_id():
            return None
        ids = {name: service.person_id(name, create=False) for name in self.slugs}
        if not all(ids.values()) or len(set(ids.values())) != len(ids):
            return None
        values = [service.config["instance_id"], service._pairing_id(), self.camera,
                  service.config["cameras"][self.camera], assignment[0], service._grants[self.camera], list(ids.items())]
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest(), ids

    def ready(self, service):
        if self.pins is not None:
            return
        try:
            with service._lock:
                pins = self._scope(service)
            if pins is None:
                log.warning("HA receipts inactive: door or identities not bound")
                return
            # A distinct readiness event permits sender verification without a simulated grant.
            _post(READY, {"scope": pins[0], "camera": self.camera, "members": len(self.slugs)})
            self.pins = pins
            if self.each_grant:
                log.info("HA receipts: one per authorized request, no receipt cooldown")
            log.info("HA receipts ready for %s (%d members), scope %s", self.camera, len(self.slugs), pins[0])
        except Exception:
            log.warning("HA receipt setup failed; no receipt will be sent")

    def publish(self, service, job):
        try:
            self._publish(service, job)
        except Exception:
            log.warning("HA receipt unavailable; no retry")

    def _publish(self, service, job):
        event, result, rid = job["event"], job["result"], job["request_id"]
        slug, frames = event.get("slug"), event.get("liveness_frames")
        if (not self.pins or slug not in self.slugs or event.get("camera") != self.camera
                or event.get("native") is not True or event.get("evidence_source") != "bounded_local_stream"
                or event.get("liveness_confirmed") is not True or type(frames) is not int or frames < 3
                or not event.get("stream_proof") or event.get("event_ended")
                or job.get("failure_reason") or not result or result.get("event_id") != rid
                or result.get("status") != "relay_activated" or result.get("reason") != "output_on"
                or result.get("execution_confirmed") is not True):
            return
        walk = getattr(service.processor, "setup_walk_test", None)
        with (walk.delivery(self.camera) if walk is not None else nullcontext(True)) as allowed:
            if not allowed:
                return
            with service._lock:
                if (service.transport is not job["transport"] or service.not_ready() is not None
                        or not service.processor.camera_enabled(self.camera)
                        or service.assignment(self.camera) != event["assignment"]
                        or service.config["cameras"][self.camera] != event["camera_id"]
                        or self.pins[1][slug] != event["person_id"]
                        or service.person_id(slug) != event['person_id']
                        or self._scope(service) != self.pins
                        or rid != door_event_id(service.config["instance_id"], event["event_id"],
                                              event["person_id"], event["camera_id"])):
                    return
            def fresh():
                return (time.time() < job["deadline"] and time.monotonic() < job["monotonic_deadline"]
                        and 0 <= time.time() - event["evidence_ts"] < 10
                        and 0 <= time.perf_counter() - job["last_response"] < 1)
            if not fresh():
                return
            if not service.journal.reserve_receipt(rid, self.camera, slug, visit=event.get("path_visit"),
                                                   each_grant=self.each_grant):
                log.info("HA Access1 receipt suppressed by duplicate or journal guard" if self.each_grant else
                         "HA Access1 receipt suppressed by duplicate, cooldown or journal guard")
                return
            with service._lock:
                if (service.transport is not job["transport"] or service.not_ready() is not None
                        or not service.processor.camera_enabled(self.camera)
                        or service.assignment(self.camera) != event["assignment"]
                        or self._scope(service) != self.pins or not fresh()):
                    return
            issued = time.time()
            started = time.perf_counter()
            _post(CONFIRMED, {"scope": self.pins[0], "camera": self.camera, "member": self.slugs.index(slug)+1,
                              "event_id": str(UUID(rid)), "live_frames": frames, "issued_at": issued,
                              "expires_at": min(job["deadline"], issued+1.5)})
            log.info("HA Access1 receipt delivered for %s: controller_ms=%.1f local_ms=%.1f ha_ms=%.1f polls=%d",
                     self.camera, (job["last_response"] - job.get("sent",job["last_response"]))*1000,
                     (started-job["last_response"])*1000, (time.perf_counter()-started)*1000, job.get("polls",0))
