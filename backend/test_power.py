"""Power health: counted from the side, never part of playback."""
import os
import tempfile
import unittest
from unittest import mock

import power


class TickTests(unittest.TestCase):
    def setUp(self):
        self.m = power.PowerMonitor()

    def test_without_a_sensor_everything_is_unknown_and_quiet(self):
        self.m.tick(None, "playing")
        snap = self.m.snapshot()
        self.assertFalse(snap["available"])
        self.assertFalse(snap["low_now"])
        self.assertEqual(snap["events"], 0)
        self.assertFalse(self.m.playback_warning())

    def test_one_drop_is_one_event_however_long_it_lasts(self):
        for low in (False, True, True, True, False, False, True):
            self.m.tick(low, "idle", now=100.0)
        snap = self.m.snapshot()
        self.assertTrue(snap["available"])
        self.assertEqual(snap["events"], 2)
        self.assertEqual(snap["during_playback"], 0)
        self.assertEqual(snap["last_event"], 100.0)
        self.assertTrue(snap["low_now"])

    def test_drop_while_idle_does_not_mark_the_playback(self):
        self.m.tick(True, "loaded")
        self.m.tick(False, "loaded")
        self.m.tick(False, "playing")
        self.assertFalse(self.m.playback_warning())

    def test_drop_during_playback_marks_it_until_the_next_play(self):
        self.m.tick(False, "playing")
        self.m.tick(True, "playing")
        self.m.tick(False, "playing")
        self.assertTrue(self.m.playback_warning())
        self.assertEqual(self.m.snapshot()["during_playback"], 1)
        self.m.tick(False, "paused")
        self.assertTrue(self.m.playback_warning())      # pause keeps the playback
        self.m.tick(False, "playing")
        self.assertTrue(self.m.playback_warning())
        self.m.tick(False, "loaded")
        self.assertFalse(self.m.playback_warning())     # nothing playing, nothing to mark
        self.m.tick(False, "playing")
        self.assertFalse(self.m.playback_warning())     # a new Play starts clean

    def test_supply_already_low_when_play_starts_marks_it(self):
        self.m.tick(True, "loaded")
        self.m.tick(True, "playing")
        self.assertTrue(self.m.playback_warning())
        self.assertEqual(self.m.snapshot()["events"], 1)

    def test_noted_counters(self):
        for kind in ("drive_stalls", "drive_stalls", "drive_lost", "dac_lost", "bogus"):
            self.m.note(kind)
        snap = self.m.snapshot()
        self.assertEqual((snap["drive_stalls"], snap["drive_lost"], snap["dac_lost"]), (2, 1, 1))
        self.assertNotIn("bogus", snap)


class SensorTests(unittest.TestCase):
    def test_reads_the_alarm_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "in0_lcrit_alarm")
            for text, expected in (("0\n", False), ("1\n", True)):
                with open(path, "w") as f:
                    f.write(text)
                self.assertIs(power.read_sensor(path), expected)
            self.assertIsNone(power.read_sensor(os.path.join(d, "missing")))
        self.assertIsNone(power.read_sensor(None))

    def test_finds_only_the_raspberry_pi_sensor(self):
        with tempfile.TemporaryDirectory() as d:
            for i, name in enumerate(("cpu_thermal", "rpi_volt")):
                os.makedirs(os.path.join(d, f"hwmon{i}"))
                with open(os.path.join(d, f"hwmon{i}", "name"), "w") as f:
                    f.write(name + "\n")
            names = sorted(os.path.join(d, f"hwmon{i}", "name") for i in range(2))
            with mock.patch.object(power.glob, "glob", return_value=names):
                self.assertEqual(power.find_sensor(), os.path.join(d, "hwmon1", "") + "in0_lcrit_alarm")
            with mock.patch.object(power.glob, "glob", return_value=names[:1]):
                self.assertIsNone(power.find_sensor())


class WiringTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(power, "_monitor", power.PowerMonitor())
        self.m = patcher.start()
        self.addCleanup(patcher.stop)

    def test_status_carries_the_playback_marker(self):
        import main
        from state import CDState, get_state
        state = get_state()
        saved = state.__dict__.copy()
        self.addCleanup(lambda: state.__dict__.update(saved))
        state.reset()
        self.m.tick(True, "playing")
        main._sync_player_status(state)                 # idle state: still refreshed
        self.assertTrue(state.to_status_dict()["power_warning"])
        self.m.tick(False, "loaded")
        main._sync_player_status(state)
        self.assertFalse(state.to_status_dict()["power_warning"])
        self.assertEqual(state.state, CDState.IDLE)

    def test_a_stalled_drive_is_counted(self):
        import main
        from state import get_state
        state = get_state()
        saved = state.__dict__.copy()
        self.addCleanup(lambda: state.__dict__.update(saved))
        with mock.patch.object(main, "_schedule_broadcast"):
            main._mark_drive_stalled(state)
        self.assertEqual(self.m.snapshot()["drive_stalls"], 1)

    def test_dac_lost_counts_only_when_it_was_playing(self):
        import main
        from state import get_state
        state = get_state()
        saved = state.__dict__.copy()
        self.addCleanup(lambda: state.__dict__.update(saved))
        for name in ("_alsa_devices", "_audio_snapshot"):
            self.addCleanup(setattr, main, name, getattr(main, name))
        devices = [{"id": "hw:0,0", "is_usb": False, "name": "internal"}]
        for output, expected in ((None, 0), ("hw:2,0", 1)):
            with mock.patch.object(main.cd_reader, "enumerate_alsa_devices", return_value=devices), \
                 mock.patch.object(main.player, "active_output", return_value=output), \
                 mock.patch.object(main.player, "stop"), \
                 mock.patch.object(main, "_schedule_broadcast"):
                main._refresh_audio_devices("test")
            self.assertEqual(self.m.snapshot()["dac_lost"], expected)


if __name__ == "__main__":
    unittest.main()
