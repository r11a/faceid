"""Entry acquisition experiment for the isolated benchmark only."""

from app.liveness import MIN_PAD_FACE_PX
from app.native_source import CONFIRM_WINDOW, DOOR_BURST_FPS, Watcher
from app.presence import STALE_SECONDS


class EntryDetail(list):
    """One entry search with the last observed camera quality requirements."""

    def __init__(self, boxes, minimum, quality):
        super().__init__(boxes)
        self.minimum, self.quality = minimum, quality

    @staticmethod
    def near(size, minimum):
        return size >= max(MIN_PAD_FACE_PX, .85 * minimum)


class EntryWatcher(Watcher):
    def __init__(self, source, camera, url, profile):
        super().__init__(source, camera, url, profile)
        if self.shadow or not self.pad_required or not source.processor.access1.door_camera(camera):
            raise ValueError("Entry trial requires a native camera with mandatory liveness and a test sink")
        self.entry_lead = False
        self.entry_start_wake = False
        self._lead = None
        self.entry_quality = False
        self._quality_key = None
        self._detail_minimum = None
        self._quality_budget = (None, 0)
        self.quality_turns = 0

    def _dispatch_detection(self, record, faces, backend_generation, engine, now):
        self._quality_key = None
        if not self.entry_quality or record is None or not record.get("whole_picture", True):
            return super()._dispatch_detection(record, faces, backend_generation, engine, now)
        gate = {}
        result = super()._dispatch_detection(
            dict(record, entry_quality=gate), faces, backend_generation, engine, now
        )
        if gate and self.last_frame == (record["generation"], record["sequence"]):
            self._offer_quality_turn(gate)
        return result

    def _quality_subject(self):
        if (not self.entry_quality or not self.entry_sample_wake or not self.fast_recognition
                or self.stop_event.is_set() or not self._door_burst(self.source.clock())
                or not self.last_frame or self.last_frame[0] != self.reader.generation
                or self.last_backend_generation != getattr(self.source.processor.engine, "backend_generation", 0)):
            return None
        person = self.people[0]
        state = self._event_state(person)
        if (self.source.clock() - person.opened > CONFIRM_WINDOW or person.priority_used
                or not state.get("direct_local") or state.get("local_only") or state.get("done")
                or state.get("access_submitted") or state.get("stream_samples")
                or state.get("liveness_history") or state.get("liveness_subject")):
            return None
        return person

    def _offer_quality_turn(self, gate):
        # Reuse the actual decision gates. Size proximity affects scheduling only.
        if (gate.get("candidate_count") != 1 or gate.get("usable_count") != 0
                or gate.get("size_rejected_count") != 1 or gate.get("roi_rejected_count") != 0
                or gate.get("score_rejected_count") != 0 or gate.get("detection_rejected_count") != 0
                or not EntryDetail.near(gate["largest_face_px"], gate["minimum_face_px"])):
            return
        person = self._quality_subject()
        if not person:
            return
        key = (person.event, self.last_frame, self.last_backend_generation)
        previous, taken = self._quality_budget
        if previous and previous[0] != person.event:
            taken = 0
        if taken < 6 and previous != key:
            self._detail_minimum = gate["minimum_face_px"]
            self._quality_key = key
            self._quality_budget = (key, taken + 1)
            self.quality_turns += 1

    def _pad_followup(self, *, approaching=False):
        # The native scheduler reserves entry priority for actual PAD samples.
        # A near miss may use only its bounded approach lane and a fresh decode.
        native = super()._pad_followup(approaching=approaching)
        if native or not approaching or self._quality_key is None:
            return native
        person = self._quality_subject()
        if person and self._quality_key == (person.event, self.last_frame, self.last_backend_generation):
            return [person]
        return []

    def _pending_live_sample(self, state):
        history = state.get("liveness_history") or ()
        return (bool(history) and history[-1].get("live") is True
                and state.get("local_sample_at") == self.last_frame_at
                and bool(state.get("liveness_subject") and state.get("stream_samples"))
                and (state.get("stream_liveness") or {}).get("state") == "pending")

    def _late_capture(self, now):
        # Called only inside the fresh GPU/decode checks in _wait_next. A
        # distant approach can consume the opening burst before PAD begins.
        # Wake on the next decode, with no extra queue priority or evidence.
        if (not self.entry_quality or not self.pad_required or self.shadow
                or not self._single_frame or len(self.people) != 1 or self.state != "face"):
            return False
        person = self.people[0]
        if (not person.event or not person.streak or person.settled
                or not CONFIRM_WINDOW < now - person.opened <= 2 * CONFIRM_WINDOW):
            return False
        state = self._event_state(person)
        if (not state.get("direct_local") or state.get("done") or state.get("local_only")
                or state.get("access_submitted") or state.get("liveness_blocked")):
            return False
        if state.get("liveness_history"):
            return self._pending_live_sample(state)
        key, _ = self._quality_budget
        return (state.get("night_probe_at") == self.last_frame_at
                or bool(key and key[0] == person.event and key[1][0] == self.last_frame[0]
                        and key[2] == self.last_backend_generation))

    def _selection(self, confirming):
        selection = super()._selection(confirming)
        key, _ = self._quality_budget
        if (not key or not confirming or not self.entry_quality or not self.entry_sample_wake
                or not self.fast_recognition or not selection.get("around")
                or self.stop_event.is_set() or not self._door_burst(self.source.clock())):
            return selection
        person = self.people[0]
        state = self._event_state(person)
        if (key[0] == person.event and key[1][0] == self.reader.generation
                and key[2] == getattr(self.source.processor.engine, "backend_generation", 0)
                and self.source.clock() - person.opened <= CONFIRM_WINDOW
                and state.get("direct_local") and not state.get("done") and not state.get("local_only")
                and not state.get("access_submitted")
                # A pending proof also blocks access. Only the next camera
                # search may continue, never the access decision itself.
                and (not state.get("liveness_blocked") or self._pending_live_sample(state))):
            selection["around"] = EntryDetail(selection["around"], self._detail_minimum,
                                              self.source.processor.min_face_quality)
        return selection

    def _entry_region(self, record):
        # A crop can shrink a marginal face below the PAD size floor. Prefer
        # the normal whole-image detector for the bounded proof burst. The
        # engine still searches near the old box if the full scan misses it.
        around, whole = super()._entry_region(record)
        if (
            not whole
            and self.entry_sample_wake
            and self.fast_recognition
            and self._door_burst(self.source.clock())
        ):
            return around, True
        return around, whole

    def _wait_next(self, began, clock):
        # The native scheduler already wakes on each pending proof sample.
        # Reuse its single insufficient-face turn before a subject is bound.
        # After an empty motion wake, allow one ordinary scan if the scene
        # still changes. Never propagate the motion flag to the extra scan.
        now = clock()
        lead, self._lead = self._lead, None
        if ((self.entry_lead or self.entry_start_wake) and self.entry_sample_wake and self.fast_recognition
                and self.last_frame is None and not self.people and self.missing_frame
                and not self.stop_event.is_set() and self._on_gpu()
                and hasattr(type(self.reader), "wait_for_change")):
            # The stream clock rejects the initial buffered images. Use the
            # reader's notification instead of polling at the idle cadence.
            # Remember even an unusable decode so it cannot spin the watcher.
            deadline = began + 1 / self.rate()
            if self._full_due is not None:
                deadline = min(deadline, self._full_due)
                self._full_due = None
            self._motion_wake = False
            self._woken_by = self.reader.wait_for_change(self._woken_by, max(0.0, deadline - now))
            return
        if (
            self.entry_sample_wake
            and self.fast_recognition
            and not self.stop_event.is_set()
            and not self.missing_frame
            and self.last_frame
            and self.last_frame != self._entry_waited
            and self.last_frame_at is not None
            and 0 <= now - self.last_frame_at <= STALE_SECONDS
            and self.last_frame[0] == self.reader.generation
            and self.last_backend_generation == getattr(self.source.processor.engine, "backend_generation", 0)
            and self._on_gpu()
            and hasattr(type(self.reader), "wait_for_change")
        ):
            # After the existing one-frame motion wake, sample up to four
            # more fresh decodes while the scene keeps changing. A lead
            # turn cannot renew its own budget or claim scheduler priority.
            continuing = (
                self.entry_lead and lead is not None and lead[:2] == (self.last_frame, self.last_backend_generation)
                and now < lead[2]
            )
            motion = (
                (self._motion_wake or continuing)
                and not self.people
                and self.state == "no_face"
                and self.empty_since is not None
                and self._idle_view is not None
            )
            if motion or self._late_capture(now) or (self._door_burst(now) and self._pad_followup(approaching=True)):
                self._motion_wake = False
                self._entry_waited = self.last_frame
                deadline = began + 1 / max(self.rate(), DOOR_BURST_FPS)
                if self._full_due is not None:
                    deadline = min(deadline, self._full_due)
                if deadline > now:
                    key = self.reader.wait_for_change(self.last_frame, deadline - now)
                    if (
                        key
                        and key[0] == self.last_frame[0]
                        and key[1] > self.last_frame[1]
                        and not self.stop_event.is_set()
                        and self.reader.frame_key() == key
                    ):
                        if not motion:
                            return
                        image = self.reader.motion_image()
                        if image is not None and self._motion_hint(image):
                            if self.entry_lead:
                                until, left = (lead[2], lead[3] - 1) if continuing else (began + .625, 4)
                                if left and clock() < until:
                                    self._lead = (key, self.last_backend_generation, until, left)
                            return
        return super()._wait_next(began, clock)
