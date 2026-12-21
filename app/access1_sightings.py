"""Read-only, paired Access1 camera sightings from the local recognition audit."""
import json
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import UUID, uuid5

from fastapi import Depends, Header, HTTPException
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from . import edition


def utc_input(value):
    if not isinstance(value, str) or 'T' not in value or not value.endswith(('Z', '+00:00')):
        raise ValueError('A UTC timestamp is required')
    return value


UtcTime = Annotated[datetime, BeforeValidator(utc_input)]
EventID = Annotated[str, Field(min_length=1, max_length=256)]
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MICROSECOND = timedelta(microseconds=1)
STILL_THERE_SECONDS = 10    # as long as a visit stays open (native_source.AWAY_SECONDS)


def door_event_id(instance_id, event_id, person_id, camera_id):
    """The ID of the door request that this recognition makes, if it makes one. Access1 finds the
    request of a sighting by it, so both always come from here."""
    return str(uuid5(UUID(instance_id), json.dumps([event_id, person_id, camera_id])))


class Position(BaseModel):
    model_config = ConfigDict(extra='forbid')
    at: UtcTime
    event_id: EventID


class Query(BaseModel):
    model_config = ConfigDict(extra='forbid')
    person_id: UUID
    camera_ids: list[UUID] = Field(min_length=1, max_length=256)
    start_utc: UtcTime
    end_utc: UtcTime
    since_by_camera: dict[UUID, UtcTime] = Field(default_factory=dict, max_length=256)
    binding_start_by_camera: dict[UUID, UtcTime] = Field(default_factory=dict, max_length=256)
    limit: int = Field(default=50, ge=1, le=51, strict=True)
    after: Position | None = None

    @model_validator(mode='after')
    def bounds(self):
        if not timedelta(0) < self.end_utc - self.start_utc <= timedelta(hours=48):
            raise ValueError('Invalid sighting search window')
        cameras = set(self.camera_ids)
        if len(cameras) != len(self.camera_ids) or (self.since_by_camera.keys() | self.binding_start_by_camera.keys()) - cameras:
            raise ValueError('Invalid camera selection')
        return self


def paired(connector):
    return (connector is not None and edition.standalone()
            and getattr(connector, 'options', {}).get('paired') is True
            and connector.options.get('enabled') is True and connector.transport is not None)


def camera_at_observation(connector, camera):
    if paired(connector):
        try:
            with connector._lock:
                camera_id = connector.config['cameras'].get(camera)
                direct, floor = connector.processor.camera_profiles.sighting_origin(camera)
                known_direct = camera in connector.config.get('direct_cameras', [])
                if camera_id and direct == known_direct and type(floor) is int and floor >= 0:
                    return camera_id, floor
        except (OSError, ValueError, TypeError):
            return None
    return None


def known_person(connector, candidates, st):
    # Called under the gallery assignment lock with the actual matched gallery entry.
    # A read-only observation never provisions a missing directory identity.
    if candidates:
        try:
            slug = candidates[0][0]
            identity = connector.person_id(slug, create=False)
            bindings = st.setdefault('sighting_people', {})
            if bindings.setdefault(slug, identity) != identity:
                bindings[slug] = None  # A reused slug cannot inherit earlier evidence in this encounter.
            return (slug, bindings[slug]) if bindings[slug] else None
        except (OSError, ValueError, TypeError):
            pass
    return None


def freeze(connector, st, decision, candidates, person_id, source, walk_test):
    camera_id = st.get('sighting_camera_id')
    if (not camera_id or not person_id or not candidates or person_id[0] != decision.slug
            or st.get('sighting_walk_test') or (walk_test is not None and walk_test.active(st['camera']))
            or st.get('recovered') or st.get('polled')
            or camera_at_observation(connector, st['camera']) != camera_id):
        return None
    if source == 'bounded_local_stream' and not (
            (st.get('stream_liveness') or {}).get('confirmed') and st.get('liveness_subject') == decision.slug):
        # Camera liveness follows the camera setting (7.6.3); Access1 sightings from a
        # stream still need confirmed liveness for this person, as in S5.2.
        return None
    if source == 'secure_live_snapshot':
        at = st.get('access1_evidence_ts')
    elif source in ('snapshot', 'live_camera', 'continuous_camera', 'bounded_local_stream'):
        at = st.get('sighting_frame_ts')
    else:
        return None
    if type(at) not in (int, float) or not math.isfinite(at) or not 0 < at < 253402300799:
        return None
    return (connector.config['instance_id'], person_id[1], camera_id[0], round(at * 1_000_000), camera_id[1])


def repeats(st):
    """7.6.10: whether this person's visit to a camera woken by FaceID already has its entry. The
    history groups recognitions of five minutes; a visit ends when the person has left. None: the
    camera has no such record and the grouping decides."""
    begun = st.get('path_visit')
    if begun is None:
        return None
    return begun != st['path_event'] and st.get('recognition_occurrence') != 'camera_transition'


# A recognition without an entry of its own, and one that nobody gave to somebody else.
REPEAT = "COALESCE(sighting_repeat, COALESCE(occurrence, '') = 'presence_update')"
NOT_CORRECTED = "(ground_truth IS NULL OR ground_truth=person)"


def micros(value):
    return (value - EPOCH) // MICROSECOND


def stamp(value):
    return (EPOCH + value * MICROSECOND).isoformat(timespec='microseconds')


def eligible_cameras(connector, query):
    # Directory updates are admin operations. Verify live membership here without
    # provisioning IDs, refreshing the paired directory or reading the gallery.
    direct = connector.processor.camera_profiles.sighting_registrations()
    configured = bool(connector.processor.frigate.base.strip())
    frigate_names = set(connector._frigate_camera_names()) if configured else set()
    with connector._lock:
        names = {camera_id:name for name,camera_id in connector.config['cameras'].items()}
        direct_names = set(connector.config.get('direct_cameras', []))
    profiles = connector.processor.camera_profiles.all()
    visible = []
    for camera in query.camera_ids:
        name = names.get(str(camera))
        if not name:
            continue
        if name in direct:
            if name not in direct_names or name in frigate_names:
                continue
            floor = direct[name]
            linked = micros(query.binding_start_by_camera.get(camera, EPOCH))
            if type(floor) is not int or floor < 0 or linked < floor:
                continue
        elif name not in frigate_names or name in direct_names:
            continue
        if connector.processor.camera_enabled(name, profiles=profiles):
            visible.append(camera)
    return visible


def last_seen(con, instance_id, person_id, camera_id, at_us, event_id):
    """7.6.15: when this person was last clearly seen in this sighting, or None when nobody knows.

    The recognitions behind it that have no entry of their own belong to it, up to the next entry
    of this person and camera. Each event keeps its own last moment (`AuditStore.sighting_left`)."""
    # The plain comparison beside each pair of time and event lets SQLite use the sightings index.
    key = (instance_id, person_id, camera_id, at_us, at_us, event_id)
    later = f"""FROM events WHERE sighting_instance_id=? AND sighting_person_id=? AND sighting_camera_id=?
                 AND sighting_at_us >= ? AND (sighting_at_us, event_id COLLATE BINARY) > (?,?) AND status='recognized'"""
    order = " ORDER BY sighting_at_us {0}, event_id COLLATE BINARY {0} LIMIT 1"
    following = con.execute(f"SELECT sighting_at_us, event_id {later} AND NOT {REPEAT}" + order.format('ASC'), key).fetchone()
    within, args = ('', ()) if following is None else (
        ' AND sighting_at_us <= ? AND (sighting_at_us, event_id COLLATE BINARY) < (?,?)', (following[0], *following))
    row = con.execute(f"SELECT sighting_at_us, sighting_last_us {later} AND {NOT_CORRECTED}{within}"
                      + order.format('DESC'), (*key, *args)).fetchone()
    if row is None:
        row = con.execute("SELECT sighting_at_us, sighting_last_us FROM events WHERE event_id=?", (event_id,)).fetchone()
    if row is None or row[1] is None:
        return None         # still there, or lost from view (video, restart, crossing faces)
    last = max(row)
    if following is None and time.time() * 1_000_000 - last < STILL_THERE_SECONDS * 1_000_000:
        return None         # may be back in a moment
    return last


def search(audit, instance_id, query, details=False):
    # Apply per-camera mapping start times and the complete cursor before paging.
    slots = ','.join('(?,?,?)' for _ in query.camera_ids)
    args = []
    for camera in query.camera_ids:
        lower = max(query.start_utc, query.since_by_camera.get(camera, query.start_utc),
                    query.binding_start_by_camera.get(camera, query.start_utc))
        args.extend((str(camera), micros(lower), micros(query.binding_start_by_camera.get(camera, EPOCH))))
    sql = f"""
        WITH visible(camera_id, since_us, linked_us) AS (VALUES {slots})
        SELECT event_id, sighting_camera_id, sighting_at_us
          FROM events JOIN visible ON camera_id=sighting_camera_id
         WHERE sighting_instance_id=? AND sighting_person_id=? AND status='recognized'
           AND length(event_id) BETWEEN 1 AND 256
           AND {NOT_CORRECTED}
           AND NOT {REPEAT}
           AND sighting_at_us >= since_us AND sighting_at_us < ?
           AND sighting_binding_floor_us <= linked_us
    """
    args.extend((instance_id, str(query.person_id), micros(query.end_utc)))
    if query.after:
        sql += " AND (sighting_at_us, event_id COLLATE BINARY) > (?,?)"
        args.extend((micros(query.after.at), query.after.event_id))
    sql += " ORDER BY sighting_at_us ASC, event_id COLLATE BINARY ASC LIMIT ?"
    args.append(query.limit + 1)
    with audit._connection() as con:
        rows = con.execute(sql, args).fetchall()
        more, rows, person = len(rows) > query.limit, rows[:query.limit], str(query.person_id)
        items = [{'event_id': event_id, 'person_id': person, 'camera_id': camera, 'at': stamp(timestamp)}
                 for event_id, camera, timestamp in rows]
        if details:
            for item, (event_id, camera, timestamp) in zip(items, rows):
                last = last_seen(con, instance_id, person, camera, timestamp, event_id)
                item.update(door_event_id=door_event_id(instance_id, event_id, person, camera),
                            last_seen=None if last is None else stamp(last))
    return {'instance_id': instance_id, 'more': more, 'items': items}


def register(app, connector, directory_auth, listener_token):
    @app.post('/access1/v1/sightings', dependencies=[Depends(directory_auth)])
    def sightings(query: Query, x_access1_sightings: str = Header(default='')):
        # 7.6.15: '2' asks for `door_event_id` and `last_seen` too. Any other Access1 gets today's answer.
        # An in-flight old listener must lose access on disconnect/re-pair.
        with connector._lock:
            if not paired(connector) or listener_token != connector.options.get('directory_token'):
                raise HTTPException(403, 'Approved Access1 pairing is required')
            instance_id = connector.config['instance_id']
        try:
            valid = eligible_cameras(connector, query)
        except (OSError, ValueError, TypeError):
            raise HTTPException(503, 'Camera catalogue unavailable') from None
        result = search(connector.audit, instance_id, query.model_copy(update={'camera_ids':valid}),
                        x_access1_sightings == '2') if valid else {
            'instance_id':instance_id, 'more':False, 'items':[]}
        with connector._lock:
            if (not paired(connector) or connector.config['instance_id'] != instance_id
                    or listener_token != connector.options.get('directory_token')):
                raise HTTPException(403, 'Approved Access1 pairing is required')
        return result
