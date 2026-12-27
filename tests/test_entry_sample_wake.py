"""8.0.0 shadow experiment. A decoder wake can never substitute for proof."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_pad_scheduling
from scripts.entry_shadow.entry import EntryWatcher


class Reader(SimpleNamespace):
    """A mockable reader with methods discoverable on its class."""


class EntrySampleWakeTests(unittest.TestCase):
    def setUp(self):
        # Use the native watcher, observer, queue and fake controller from 7.10.3.
        self.case = test_pad_scheduling.PadSchedulingTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.enable_fast()
        self.w = self.case.w
        self.assertFalse(self.w.entry_sample_wake)
        self.w.entry_sample_wake = True

    def wait(self, *, changed=True):
        w = self.w
        w.stop_event.clear()
        gen, seq = w.last_frame
        now = w.source.clock()
        next_key = (gen, seq + 1)
        # A valid decode may already have arrived or arrive during the wait.
        # No image or inference accompanies the notification.
        with patch.object(w, 'reader', Reader(**vars(w.reader))), \
                patch.object(Reader, 'wait_for_change', create=True,
                          return_value=next_key if changed else w.last_frame) as notify, \
                patch.object(Reader, 'frame_key', create=True, return_value=next_key), \
                patch.object(w.stop_event, 'wait', return_value=False) as delay:
            w._wait_next(now, lambda: now + .050)
        return notify, delay

    def test_each_eligible_turn_can_wake_without_an_extra_timer(self):
        for n in (1, 2):
            self.case.step(True)
            key = self.w.last_frame
            notify, delay = self.wait()
            notify.assert_called_once()
            self.assertEqual(notify.call_args.args[0], key)
            self.assertAlmostEqual(notify.call_args.args[1], .075, places=4)
            delay.assert_not_called()
            self.assertEqual(self.w.last_frame, key)
            self.assertEqual(self.case.m.sessions[self.w.active]['st']['stream_samples'], n)
            self.assertFalse(self.case.queued())
        self.case.step(True)
        self.assertEqual([e['liveness_frames'] for e in self.case.queued()], [3])
        notify, _ = self.wait()
        notify.assert_not_called()

    def test_an_unusable_change_cannot_trigger_another_early_wait(self):
        self.case.step(True)
        notify, _ = self.wait()
        notify.assert_called_once()
        notify, delay = self.wait()
        notify.assert_not_called()
        delay.assert_called_once()
        self.assertFalse(self.case.queued())

    def test_no_stale_wakeup_and_no_change_for_default_service(self):
        self.case.step(True)
        for owner, attr, value in (
            (self.w, 'entry_sample_wake', False),
            (self.w, 'fast_recognition', False),
            (self.w, '_single_frame', False),
            (self.w, 'missing_frame', True),
            (self.w, 'pad_required', False),
            (self.w, 'shadow', True),
            (self.w.reader, 'generation', 2),
            (self.case.engine, 'native_device', 'CPU'),
            (self.case.engine, 'backend_generation', 9),
        ):
            with self.subTest(attr=attr), patch.object(owner, attr, value, create=True):
                notify, delay = self.wait()
                notify.assert_not_called()
                delay.assert_called_once()
                self.assertIsNone(self.w._entry_waited)
        self.assertFalse(self.case.queued())

    def test_timeout_and_spoof_cannot_earn_credit(self):
        self.case.step(True)
        self.wait(changed=False)
        self.case.step(False)
        notify, _ = self.wait()
        notify.assert_not_called()
        self.case.step(True)
        self.assertFalse(self.case.queued())
        self.assertEqual(self.case.m.sessions[self.w.active]['st']['stream_samples'], 1)


class EntryProofTests(unittest.TestCase):
    """Exercise the candidate through the native observer and the simulated controller."""

    def setUp(self):
        self.case = test_pad_scheduling.PadSchedulingTests()
        self.addCleanup(self.case.doCleanups)
        with patch('test_766.Watcher', EntryWatcher):
            self.case.setUp()
        self.case.enable_fast()
        self.case.w.entry_sample_wake = True

    def test_insufficient_approach_then_three_accepted_frames(self):
        self.case.step(None, 56)
        self.case.step(True, 80)
        self.case.step(True, 85)
        self.assertFalse(self.case.queued())
        self.case.step(True, 90)
        self.assertEqual([e['liveness_frames'] for e in self.case.queued()], [3])

    def test_spoof_at_last_sample_clears_proof(self):
        for value in (True, True, False, True):
            self.case.step(value)
        self.assertFalse(self.case.queued())

    def test_switching_subject_cannot_complete_previous_proof(self):
        self.case.named('Alice', 'Alice', 'Bob')
        for _ in range(3):
            self.case.step(True)
        self.assertFalse(self.case.queued())

    def test_repeat_decode_does_not_add_a_vote(self):
        self.case.step(True)
        self.case.sequence -= 1
        self.case.step(True)
        self.case.step(True)
        self.assertFalse(self.case.queued())
