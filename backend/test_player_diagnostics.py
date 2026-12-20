"""A segment that ends early records which side failed."""
import collections
import io
import subprocess
import sys
import unittest
from contextlib import ExitStack
from unittest import mock

import main
import player
from state import CDState, get_state
from test_player_raw import fake_player


class StopCauseTests(unittest.TestCase):
    def finish(self, *, reader_error=None, exit_code=None, eof=False):
        with ExitStack() as stack:
            p, processes, readers, _ = fake_player(stack)
            causes = []
            p.set_on_disc_error(lambda: causes.append(p.get_status()["stop_cause"]))
            p.play(2, 12)
            p._mpv_log = collections.deque(["[ao/alsa] Playback open error"])
            readers[-1].error = reader_error
            if exit_code is not None:
                processes[-1].poll = lambda: exit_code
            with self.assertLogs(player.logger, "ERROR") as logs:
                p._finish_segment(p._mpv_generation, eof=eof)
            return causes, logs.output[0]

    def test_reader_error_is_the_drive(self):
        causes, line = self.finish(reader_error=OSError("read failed"), exit_code=0)
        self.assertEqual(causes, ["drive"])
        self.assertIn("read failed", line)
        self.assertIn("track=2", line)

    def test_mpv_exit_with_healthy_reader_is_the_audio_output(self):
        causes, line = self.finish(exit_code=2)
        self.assertEqual(causes, ["audio_output"])
        self.assertIn("mpv_exit=2", line)
        self.assertIn("Playback open error", line)

    def test_eof_with_missing_frames_is_unknown(self):
        self.assertEqual(self.finish(eof=True)[0], ["unknown"])

    def test_stall_is_logged_as_the_drive_even_without_a_reader_error(self):
        with ExitStack() as stack:
            p, _, _, _ = fake_player(stack)
            causes = []
            p.set_on_disc_error(lambda: causes.append(p.get_status()["stop_cause"]))
            p.play(2, 12)
            with self.assertLogs(player.logger, "ERROR") as logs:
                p._report_stall(p._mpv_generation)
            self.assertEqual(causes, ["drive"])
            self.assertIn("cause=drive", logs.output[1])

    def test_natural_end_is_not_diagnosed_and_play_clears_the_cause(self):
        with ExitStack() as stack:
            p, _, _, _ = fake_player(stack)
            p._stop_cause = "audio_output"
            p.play(2, 12)
            self.assertIsNone(p.get_status()["stop_cause"])
            with mock.patch.object(p, "_diagnose_stop") as diagnose:
                p._finish_segment(p._mpv_generation, last=12)
            diagnose.assert_not_called()

    def test_active_output_only_while_a_segment_runs(self):
        with ExitStack() as stack:
            p, _, _, _ = fake_player(stack)
            self.assertIsNone(p.active_output)
            p.play(1, 12, alsa_device="hw:2,0")
            self.assertEqual(p.active_output, "hw:2,0")
            p.stop()
            self.assertIsNone(p.active_output)

    def test_log_is_drained_past_the_pipe_size_and_bounded(self):
        code = "import sys\nfor i in range(40000): print('line', i)\n"
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, bufsize=0)
        lines = collections.deque(maxlen=20)
        player.CDPlayer._drain_mpv_log(proc.stdout, lines)
        self.assertEqual(proc.wait(10), 0)
        self.assertEqual(len(lines), 20)
        self.assertEqual(lines[-1], "line 39999")

    def test_undecodable_output_is_kept(self):
        lines = collections.deque(maxlen=20)
        player.CDPlayer._drain_mpv_log(io.BytesIO(b"\xff bad\n\n"), lines)
        self.assertEqual(len(lines), 1)


class StateErrorTests(unittest.TestCase):
    def test_only_an_audio_failure_is_reported_as_one(self):
        state = get_state()
        saved = state.__dict__.copy()
        self.addCleanup(lambda: state.__dict__.update(saved))
        for cause, expected in (("audio_output", "audio_output"), ("drive", None), ("unknown", None)):
            state.state, state.error = CDState.PLAYING, None
            with mock.patch.object(player, "get_player_status",
                                   return_value={"error": None, "stop_cause": cause}), \
                 mock.patch.object(player, "stop"), \
                 mock.patch.object(main.cd_reader, "disc_media_present", return_value=True), \
                 mock.patch.object(main, "_schedule_broadcast"):
                main._on_disc_error()
            self.assertEqual(state.state, CDState.LOADED)
            self.assertEqual(state.error, expected)


if __name__ == "__main__":
    unittest.main()
