"""Test doubles for FaceID's door cameras (7.6.16): switched on in FaceID, assigned by Access1."""
import threading

from app.access1_transport import DoorList

PAIRED = dict(access1_url='https://offline.invalid', access1_token='acs_face_' + 'x' * 40)


def doors(*camera_ids, bindings=None, events=True, enabled=True):
    """Access1's answer to a pool: these cameras have a reader."""
    value = DoorList(camera_ids)
    value.pool_version, value.sync_events, value.requests_enabled = 1, events, enabled
    value.bindings = {camera: 'door' for camera in camera_ids} if bindings is None else bindings
    return value


def switch_on(connector, *names):
    """The administrator's switch, without a profile file."""
    grants = {name: f'on-{name}' for name in names}
    profiles = connector.processor.camera_profiles
    if not hasattr(getattr(profiles, '_lock', None), '__enter__'):
        profiles._lock = threading.RLock()
    profiles.door_grants = lambda: dict(grants)
    connector.grants_changed()


def use_doors(connector, *camera_ids, bindings=None):
    """These cameras open doors now: switched on, and confirmed by Access1."""
    names = {camera_id: name for name, camera_id in connector.config['cameras'].items()}
    switch_on(connector, *(names[camera] for camera in camera_ids if camera in names))
    connector._doors = {camera: f'on-{names[camera]}' if camera in names else 'elsewhere' for camera in camera_ids}
    connector._acknowledged = dict(connector._doors)
    connector._bindings = doors(*camera_ids, bindings=bindings).bindings
    connector.doors_verified, connector.requests_enabled, connector.sync_block = True, True, None


class Access1:
    """The other side of the agreed exchange: takes pools, keeps assignments, checks every request."""

    def __init__(self, version=1):
        self.version, self.revision, self.grants, self.assigned = version, 0, {}, {}
        self.enabled, self.failure, self.pools, self.calls, self.number = True, None, [], [], 0

    def assign(self, camera):
        assert camera in self.grants, 'only a camera FaceID offers can be picked'
        self.number += 1
        self.assigned[camera] = f'binding-{self.number}'

    def report_security(self, instance, secure, pool=None):
        if self.failure is not None:
            raise self.failure
        value = DoorList()
        value.pool_version = self.version
        if pool is None:
            return value
        if self.version is None:
            raise ValueError('access1_http_422')
        self.pools.append(pool)
        grants = {item['camera_id']: item['activation_id'] for item in pool['grants']}
        if pool['revision'] < self.revision or pool['revision'] == self.revision and grants != self.grants:
            raise ValueError('access1_http_409')
        self.assigned = {camera: binding for camera, binding in self.assigned.items()
                         if camera in grants and grants[camera] == self.grants.get(camera)}
        self.revision, self.grants = pool['revision'], grants
        return doors(*self.assigned, bindings=dict(self.assigned), enabled=self.enabled)

    def call(self, method, request_id, payload=None):
        self.calls.append(payload)
        binding = self.assigned.get(payload['camera_id'])
        allowed = self.enabled and binding is not None and payload.get('camera_binding') == binding
        return {'status': 'accepted'} if allowed else {'status': 'denied', 'reason': 'faceid_camera_reassigned'}


def wire(connector, profiles, access1):
    """As main.py connects them, with a real profile store."""
    profiles.__dict__.pop('door_grants', None)
    connector.processor.camera_profiles = profiles
    connector.options = dict(PAIRED)
    profiles.door_pairing = lambda: connector.pairing
    profiles.on_change = connector.grants_changed
    connector.connect(access1)
    connector.claims_ready = True
