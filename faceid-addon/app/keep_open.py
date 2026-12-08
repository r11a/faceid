"""6.9.9 keep-open cameras: their stream reader stays connected between person events.

A pass on such a camera starts on a connected stream (no RTSP connect / keyframe wait).
Only cameras that are on, use a stream source (Frigate restream or direct RTSP) with the
local-network trust the stream path requires, and have the switch on are kept. The same URL
choice as the stream path is used, so an event reuses the kept reader. Recognition, its
rules and Access1 are unchanged; the cost is one camera decoding continuously.
"""
import logging
import threading

log = logging.getLogger("faceid.keep_open")


class KeepOpen:
    INTERVAL = 10.0  # also picks up Frigate config, stream choice and decode changes

    def __init__(self, processor):
        self.processor = processor
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.thread = None
        self.failed = set()

    def sources(self):
        processor = self.processor
        profiles = getattr(processor, "camera_profiles", None)
        frigate = getattr(processor, "frigate", None)
        if profiles is None or frigate is None:
            return {}
        result = {}
        for camera in profiles.keep_open_cameras():
            try:
                if not processor.camera_enabled(camera):
                    continue
                profile, direct, _ = profiles.observation_config(camera)
                if profile.get("event_source") == "native":
                    continue  # The trigger owns the reader also used for native recognition.
                source = profile.get("observation_source", "snapshots")
                if source == "snapshots" or not profile.get("trust_local_video_network"):
                    continue
                if source == "direct_rtsp":
                    from .acquisition_diagnostics import validate_direct
                    url = validate_direct(direct)
                else:
                    url = frigate._live_url(camera)
                if url:
                    result[camera] = url
                self.failed.discard(camera)
            except Exception:
                if camera not in self.failed:  # never log stream addresses
                    self.failed.add(camera)
                    log.warning("keep-open: %s has no usable stream source yet", camera)
        return result

    def sync(self):
        pool = getattr(getattr(self.processor, "frigate", None), "live_frames", None)
        if pool is None:
            return
        with self.lock:
            try:
                pool.set_kept(self.sources())
            except Exception:
                log.exception("keep-open: sync failed; readers unchanged")

    def _run(self):
        while not self.stop_event.is_set():
            self.sync()
            self.stop_event.wait(self.INTERVAL)

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True, name="faceid-keep-open")
            self.thread.start()

    def stop(self):
        self.stop_event.set()
