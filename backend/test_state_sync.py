"""The displayed state follows the player through polls that land mid-command."""
import unittest
from contextlib import ExitStack
from unittest import mock

import main
import player
from state import CDState, TrackInfo, get_state
from test_player_raw import fake_player


class Base(unittest.TestCase):
    def setUp(self):
        state = get_state()
        saved = state.__dict__.copy()
        self.addCleanup(lambda: state.__dict__.update(saved))
        state.reset()
        state.disc_id = "disc-1"
        state.tracks = [TrackInfo(n, f"Title {n}", 10) for n in range(1, 13)]
        self.state = state
        patcher = mock.patch.object(main, "_schedule_broadcast")
        patcher.start()
        self.addCleanup(patcher.stop)

    def status(self, **values):
        return mock.patch.object(player, "get_player_status", return_value=values)


class TrackEndTests(Base):
    def test_end_of_disc_is_recorded_after_a_poll_already_saw_the_stop(self):
        self.state.state = CDState.LOADED       # what the poll left behind
        self.state.track_number, self.state.track_title, self.state.elapsed = 12, "Title 12", 9
        with self.status(state="stop", song="0"), self.assertLogs(main.logger, "INFO") as logs:
            main._on_track_end(12)
        self.assertIn("End of disc reached", logs.output[0])
        self.assertEqual(self.state.state, CDState.LOADED)
        self.assertEqual((self.state.track_number, self.state.track_title, self.state.elapsed),
                         (0, None, 0))

    def test_end_of_disc_while_the_state_says_paused(self):
        self.state.state, self.state.track_number = CDState.PAUSED, 12
        with self.status(state="stop", song="0"):
            main._on_track_end(12)
        self.assertEqual(self.state.state, CDState.LOADED)
        self.assertEqual(self.state.track_number, 0)

    def test_removed_disc_is_left_alone(self):
        self.state.reset()
        with self.status(state="stop", song="0"):
            main._on_track_end(12)
        self.assertEqual(self.state.state, CDState.IDLE)
        main._schedule_broadcast.assert_not_called()

    def test_boundary_crossed_just_before_a_pause_is_not_the_end_of_the_disc(self):
        self.state.state, self.state.track_number = CDState.PAUSED, 2
        with self.status(state="pause", song="2"):
            main._on_track_end(2)
        self.assertEqual(self.state.state, CDState.PAUSED)
        self.assertEqual((self.state.track_number, self.state.track_title), (3, "Title 3"))


class SyncTests(Base):
    def test_running_player_wins_over_a_stopped_state(self):
        self.state.state = CDState.LOADED       # end-of-disc callback ran after Play was pressed
        with self.status(state="play", song="0", elapsed="3.2"):
            main._sync_player_status(self.state)
        self.assertEqual(self.state.state, CDState.PLAYING)
        self.assertEqual((self.state.track_number, self.state.track_title, self.state.elapsed),
                         (1, "Title 1", 3))

    def test_track_already_set_by_the_command_is_kept(self):
        self.state.state = CDState.LOADED
        self.state.track_number, self.state.track_title = 5, "Kept"
        with self.status(state="pause", song="4"):
            main._sync_player_status(self.state)
        self.assertEqual(self.state.state, CDState.PAUSED)
        self.assertEqual(self.state.track_title, "Kept")

    def test_stopped_player_leaves_a_loaded_disc_untouched(self):
        self.state.state = CDState.LOADED
        self.state.track_number, self.state.read_errors = 4, 7
        with self.status(state="stop", song="0", read_errors=0):
            main._sync_player_status(self.state)
        self.assertEqual(self.state.state, CDState.LOADED)
        self.assertEqual((self.state.track_number, self.state.read_errors), (4, 7))

    def test_no_disc_is_never_promoted(self):
        self.state.reset()
        with self.status(state="play", song="0"):
            main._sync_player_status(self.state)
        self.assertEqual(self.state.state, CDState.IDLE)


class PlayerAndStateTests(Base):
    """The real player object against the real callbacks."""

    def player(self, stack):
        p, processes, readers, _ = fake_player(stack)
        stack.enter_context(mock.patch.object(player, "_player", p))
        p.set_on_track_end(main._on_track_end)
        return p, processes, readers

    def test_poll_between_mpv_exit_and_the_monitor_does_not_hide_the_end(self):
        with ExitStack() as stack:
            p, processes, readers = self.player(stack)
            self.state.state, self.state.track_number = CDState.PLAYING, 12
            p.play(12, 12)
            readers[-1].finished.set()
            p._writer.frames_written = 750
            processes[-1].terminated = True          # mpv played the last sample and left
            main._sync_player_status(self.state)     # a /status poll gets there first
            self.assertEqual((self.state.state, self.state.track_number), (CDState.LOADED, 12))
            p._finish_segment(p._mpv_generation, last=12)
            self.assertEqual((self.state.state, self.state.track_number), (CDState.LOADED, 0))

    def test_poll_between_stop_and_start_of_a_skip_heals(self):
        with ExitStack() as stack:
            p, _, _ = self.player(stack)
            self.state.state, self.state.track_number = CDState.PLAYING, 3
            p.play(3, 12)
            real_stop = p._stop_mpv

            def stop_then_poll():
                real_stop()
                main._sync_player_status(self.state)     # sees the gap between two segments
                self.assertEqual(self.state.state, CDState.LOADED)

            with mock.patch.object(p, "_stop_mpv", side_effect=stop_then_poll):
                player.next_track()
            main._sync_player_status(self.state)
            self.assertEqual((self.state.state, self.state.track_number, self.state.track_title),
                             (CDState.PLAYING, 4, "Title 4"))


if __name__ == "__main__":
    unittest.main()
