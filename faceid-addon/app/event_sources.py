"""S3 event-source interface: who wakes the stream observer, and where its video comes from.

A source turns its own events into `Sighting` records for `StreamObservations.sighting`.
Today there is one source, Frigate over MQTT (`FrigateMqttSource`), and one media provider,
Frigate (`FrigateMedia`: go2rtc restream, snapshot anchor, detect size). Behaviour is the
code that was inline in `stream_observation.py` and `mqtt_listener.py`, moved here unchanged.

A later native source (FaceID's own face detector) produces the same records with
`source="native"` and a box in `stream` pixels, and has no Frigate anchor.
"""
import math

FRIGATE = "frigate"
NATIVE = "native"   # S4: FaceID's own face detector (app/native_source.py)
SOURCES = (FRIGATE, NATIVE)
DEFAULT_SOURCE = FRIGATE
BOX_SPACES = ("detect", "stream")   # detect: Frigate detect pixels; stream: the decoded frame


def is_local_sighting(event_id: str) -> bool:
    """Continuous and native IDs belong to FaceID, never to Frigate's event API."""
    return event_id.startswith(("faceid-", "native-"))


def camera_source(profile) -> str:
    """The event source a camera is woken by (stored per camera; Frigate unless set)."""
    value = (profile or {}).get("event_source", DEFAULT_SOURCE)
    return value if value in SOURCES else DEFAULT_SOURCE


def frigate_box(after):
    """Validated person box (detect pixels) and its frame time from a Frigate event."""
    try:
        box = [float(value) for value in after.get('box')]
        frame_time = float(after.get('frame_time'))
    except (TypeError, ValueError):
        return None
    if (len(box) != 4 or not all(math.isfinite(v) for v in (*box, frame_time))
            or box[2] <= box[0] or box[3] <= box[1]):
        return None
    return {'box': box, 'frame_time': frame_time, 'space': 'detect'}


def sighting(*, source, event_id, camera, kind, label='person', start_time=None, ended=False,
             false_positive=False, retained=False, box=None, image=None) -> dict:
    """One normalized trigger record. `kind` is new, update or end."""
    sight = {'source': source, 'id': event_id, 'camera': camera, 'kind': kind, 'label': label,
             'start_time': start_time, 'ended': bool(ended), 'false_positive': bool(false_positive),
             'retained': bool(retained), 'box': box}
    if image is not None:
        sight['image'] = image   # S4.2: the native wake-up picture
    return sight


def from_frigate(after, kind, retained=False) -> dict:
    after = after if isinstance(after, dict) else {}
    result = sighting(source=FRIGATE, event_id=after.get('id'), camera=after.get('camera'), kind=kind,
                    label=after.get('label'), start_time=after.get('start_time'),
                    ended=bool(after.get('end_time')), false_positive=bool(after.get('false_positive')),
                    retained=retained, box=frigate_box(after))
    if not result['box'] and after.get('frame_time') is not None:
        result['frame_time'] = after['frame_time']
    if type(after.get('end_time')) in (int, float) and math.isfinite(after['end_time']) and after['end_time'] > 0:
        result['end_time'] = after['end_time']
    return result


class FrigateMqttSource:
    """Frigate's `frigate/events` messages for stream-observed cameras."""
    name = FRIGATE

    def __init__(self, observations):
        self.observations = observations

    def deliver(self, after, kind, retained=False):
        self.observations.sighting(from_frigate(after, kind, retained))


class FrigateMedia:
    """Video and association inputs from Frigate. Reads `processor.frigate` on every call,
    so a reconnected or replaced Frigate client is used at once."""
    anchors = True

    def __init__(self, processor):
        self.processor = processor

    @property
    def client(self):
        return self.processor.frigate

    def live_url(self, camera):
        return self.client._live_url(camera)

    def acquire(self, camera, url):
        return self.client.live_frames.acquire_observation(camera, url)

    def release(self, camera):
        self.client.live_frames.release_observation(camera)

    def detect_size(self, camera):
        size = getattr(self.client, 'detect_size', None)
        return size(camera) if callable(size) else None


class NativeMedia:
    """S4: video for cameras woken by FaceID's own detector. The observer shares the native
    source's always-open reader (one stream, one frame timeline); the source owns it, so
    the observer's release does nothing. No Frigate anchor and no detect size: the wake-up
    box is in the reader's own frame."""
    anchors = False
    client = None

    def __init__(self, processor, source):
        self.processor = processor
        self.source = source

    def live_url(self, camera):
        frigate = getattr(self.processor, 'frigate', None)
        return frigate._live_url(camera) if frigate is not None else None

    def acquire(self, camera, url):
        return self.source.reader(camera, url)

    def release(self, camera):
        pass

    def detect_size(self, camera):
        return None
