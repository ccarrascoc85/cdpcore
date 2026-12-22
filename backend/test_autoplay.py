"""Autoplay runs once per real insertion, through the checks of /play."""
import asyncio
import os
import tempfile
import threading
import unittest
from unittest import mock

from fastapi import HTTPException

import cd_reader
import main
import metadata
import playback_config
import player
from state import CDState, TrackInfo, get_state

TOC = [(1, 200), (2, 180)]
ALBUM = {"album": "Album", "artist": "Artist", "cover_url": None,
         "tracks": [{"number": 1, "title": "First", "duration": 200},
                    {"number": 2, "title": "Second", "duration": 180}]}


class Base(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = get_state()
        saved = state.__dict__.copy()
        self.addCleanup(lambda: state.__dict__.update(saved))
        state.reset()
        self.state = state
        self.patch(mock.patch.dict(os.environ, {"CDPCORE_CONFIG_DIR": directory.name}))
        self.patch(mock.patch.object(cd_reader, "read_disc_full", return_value=("disc-1", TOC, None)))
        self.patch(mock.patch.object(player, "prepare_disc", return_value=True))
        self.lookup = self.patch(mock.patch.object(metadata, "lookup_disc", return_value=ALBUM))

    def patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value


class MetadataAutoplayTests(Base):
    def load(self, autoplay):
        self.state.state = CDState.LOADED
        asyncio.run(main._load_disc_metadata(autoplay=autoplay))

    def test_starts_before_metadata_arrives_and_titles_follow(self):
        started = threading.Event()

        def play():
            self.assertEqual([t.title for t in self.state.tracks], ["Track 1", "Track 2"])
            self.assertFalse(self.state.loading)
            self.state.state, self.state.track_number = CDState.PLAYING, 1
            self.state.track_title = "Track 1"
            started.set()

        def lookup(disc_id):
            self.assertTrue(started.wait(5), "playback must not wait for the lookup")
            return ALBUM

        self.lookup.side_effect = lookup
        with mock.patch.object(main, "play_from_start", side_effect=play) as start:
            self.load(True)
        start.assert_called_once_with()
        self.assertEqual(self.state.state, CDState.PLAYING)
        self.assertEqual(self.state.track_title, "First")
        self.assertEqual(self.state.album, "Album")

    def test_off_or_empty_toc_does_not_start(self):
        with mock.patch.object(main, "play_from_start") as start:
            self.load(False)
            with mock.patch.object(cd_reader, "read_disc_full", return_value=(None, [], None)):
                self.load(True)
        start.assert_not_called()

    def test_refusal_leaves_the_disc_loaded(self):
        refusal = HTTPException(status_code=409, detail="audio_no_usb_dac")
        with mock.patch.object(main, "play_from_start", side_effect=refusal) as start, \
             self.assertLogs(main.logger, "WARNING") as logs:
            self.load(True)
        start.assert_called_once_with()
        self.assertIn("audio_no_usb_dac", logs.output[0])
        self.assertEqual(self.state.state, CDState.LOADED)

    def test_does_not_override_the_user(self):
        for current in (CDState.PLAYING, CDState.PAUSED, CDState.IDLE):
            self.state.state = current
            with mock.patch.object(main, "play_from_start") as start:
                main._autoplay()
            start.assert_not_called()

    def test_late_metadata_is_discarded_after_removal(self):
        def lookup(disc_id):
            self.state.reset()
            return ALBUM

        self.lookup.side_effect = lookup
        self.load(False)
        self.assertEqual(self.state.state, CDState.IDLE)
        self.assertIsNone(self.state.album)
        self.assertEqual(self.state.tracks, [])


class MonitorAutoplayTests(Base):
    """Drive the real monitor loop with a scripted drive status."""

    def run_monitor(self, statuses, enabled=True, settle=0.0, token=lambda: "drive-1", budget=60):
        """Sleeps are not waited for; they only advance the clock the monitor sees."""
        playback_config.save_settings({"autoplay": enabled})
        calls = []
        clock = [0.0]
        if callable(statuses):
            status = statuses
        else:
            script = list(statuses)

            def status():
                return script.pop(0) if len(script) > 1 else script[0]

        async def load(autoplay=False):
            calls.append(autoplay)
            self.state.disc_id = "disc-1"
            self.state.tracks = [TrackInfo(1, "Track 1", 200)]

        real_sleep = asyncio.sleep

        async def sleep(seconds):
            nonlocal budget
            budget -= 1
            if budget <= 0:
                raise asyncio.CancelledError
            clock[0] += seconds
            await real_sleep(0)

        with mock.patch.object(cd_reader, "raw_drive_status", side_effect=status), \
             mock.patch.object(cd_reader, "disc_media_present", side_effect=lambda: status() not in (1, 2)), \
             mock.patch.object(cd_reader, "read_disc_id", return_value="disc-1"), \
             mock.patch.object(cd_reader, "drive_instance", side_effect=token), \
             mock.patch.object(main, "_monotonic", side_effect=lambda: clock[0]), \
             mock.patch.object(main, "AUTOPLAY_DRIVE_SETTLE_SECONDS", settle), \
             mock.patch.object(cd_reader, "set_drive_speed", return_value=True), \
             mock.patch.object(main.cdda_source, "allow_removal", return_value=True) as unlock, \
             mock.patch.object(cd_reader, "measure_read_speed", return_value=4.0), \
             mock.patch.object(player, "cold_start_pending", return_value=False), \
             mock.patch.object(player, "drive_busy", return_value=False), \
             mock.patch.object(main, "_refresh_audio_devices"), \
             mock.patch.object(main, "_load_disc_metadata", side_effect=load), \
             mock.patch.object(main.asyncio, "sleep", side_effect=sleep):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(main._disc_monitor())
        self.unlocks = unlock.call_count
        return calls

    def test_disc_already_inside_at_startup_does_not_start(self):
        self.assertEqual(self.run_monitor([4]), [False])

    def test_tray_is_kept_unlocked_only_while_a_disc_is_loaded(self):
        self.run_monitor([4])
        self.assertGreater(self.unlocks, 5)
        self.run_monitor([1])
        self.assertEqual(self.unlocks, 0)

    def test_spin_up_at_startup_is_not_an_insertion(self):
        self.assertEqual(self.run_monitor([3, 3, 4]), [False])

    def test_insertion_starts_once(self):
        self.assertEqual(self.run_monitor([1, 1, 3, 4]), [True])

    def test_second_insertion_starts_again(self):
        self.assertEqual(self.run_monitor([4, 4, 2, 2, 4]), [False, True])

    def test_setting_off(self):
        self.assertEqual(self.run_monitor([1, 4], enabled=False), [False])

    def test_redetection_after_an_error_is_not_an_insertion(self):
        seen = []

        def status():
            # The disc never leaves; an error path resets the state once.
            if self.state.state == CDState.LOADED and not seen:
                seen.append(True)
                self.state.reset()
            return 4

        self.assertEqual(self.run_monitor(status), [False, False])

    def test_empty_reading_from_a_drive_just_attached_is_not_an_insertion(self):
        # Power-on with a disc inside: the drive says "no disc" until it has identified it.
        self.assertEqual(self.run_monitor([1, 1, 3, 4], settle=30.0), [False])

    def test_insertion_into_a_drive_that_has_settled_starts(self):
        self.assertEqual(self.run_monitor([1] * 8 + [3, 4], settle=30.0), [True])

    def test_reattached_drive_with_the_disc_inside_does_not_start(self):
        # USB or power glitch: the drive reports no disc on its way out, comes back
        # as a new device and needs a few polls to find the disc that never left.
        phase = {"name": "loaded", "polls": 0}

        def status():
            if phase["name"] == "loaded":
                phase["polls"] += 1
                if phase["polls"] > 80:             # 40 s of a quietly loaded disc
                    phase["name"] = "detached"
                    return 1                        # reading taken from the dying device
                return 4
            if phase["name"] == "detached":
                phase["name"] = "back"
                return 1
            return 4

        def token():
            return "drive-1" if phase["name"] == "loaded" else "drive-2"

        calls = self.run_monitor(status, settle=30.0, token=token, budget=200)
        self.assertEqual(calls, [False, False])

    def test_real_removal_and_insertion_on_the_same_drive_starts(self):
        phase = {"polls": 0}

        def status():
            phase["polls"] += 1
            if phase["polls"] <= 80:
                return 4
            return 2 if phase["polls"] <= 83 else 4     # tray open, then the new disc

        self.assertEqual(self.run_monitor(status, settle=30.0, budget=200), [False, True])

    def test_swap_right_after_the_drive_read_its_disc_starts(self):
        # Drive reconnected with a disc inside, then that disc is swapped at once:
        # the drive has read a disc, so its empty tray is a real removal.
        self.assertEqual(self.run_monitor([4, 4, 2, 2, 4], settle=30.0), [False, True])


class DrivePresenceTests(Base):
    """The display follows the drive itself, not only the disc."""

    run_monitor = MonitorAutoplayTests.run_monitor

    def test_no_drive_at_startup(self):
        self.assertEqual(self.run_monitor([1], token=lambda: None), [])
        self.assertFalse(self.state.drive_present)
        self.assertFalse(self.state.to_status_dict()["drive_present"])

    def test_unplugged_drive_drops_the_loaded_disc(self):
        polls = {"loaded": 0}

        def status():
            polls["loaded"] += 1
            return 4

        def token():
            return "drive-1" if polls["loaded"] < 10 else None

        self.state.drive_present = True
        lost = main.power.snapshot()["drive_lost"]
        self.assertEqual(self.run_monitor(status, token=token), [False])
        # Nothing was playing: unplugging the drive is not a playback incident.
        self.assertEqual(main.power.snapshot()["drive_lost"], lost)
        self.assertEqual(self.state.state, CDState.IDLE)
        self.assertIsNone(self.state.disc_id)
        self.assertFalse(self.state.drive_present)

    def test_drive_plugged_back_reads_the_disc_again_without_starting(self):
        seen = {"tokens": 0}

        def token():
            seen["tokens"] += 1
            if seen["tokens"] < 10:
                return "drive-1"
            return None if seen["tokens"] < 15 else "drive-2"

        self.assertEqual(self.run_monitor([4], token=token), [False, False])
        self.assertTrue(self.state.drive_present)
        self.assertEqual(self.state.disc_id, "disc-1")


class CoverFallbackTests(Base):
    """A release the Cover Art Archive has no image for still gets a cover."""

    def load(self, covers):
        self.state.state = CDState.LOADED
        fetched = []

        def fetch(url, disc_id):
            fetched.append(url)
            return covers.get(url)

        with mock.patch.object(metadata, "fetch_and_cache_cover", side_effect=fetch), \
             mock.patch.object(metadata, "fetch_itunes_cover_url",
                               return_value="https://search/cover.jpg") as search:
            asyncio.run(main._load_disc_metadata())
        return fetched, search

    def test_archive_without_image_falls_back_to_the_search(self):
        self.lookup.return_value = dict(ALBUM, cover_url="https://archive/front")
        fetched, search = self.load({"https://search/cover.jpg": "/cache/cover_disc-1.jpg"})
        self.assertEqual(fetched, ["https://archive/front", "https://search/cover.jpg"])
        search.assert_called_once_with("Artist", "Album")
        self.assertEqual(self.state.cover_url, "https://search/cover.jpg")
        self.assertEqual(self.state.cover_local_path, "/cache/cover_disc-1.jpg")

    def test_archive_image_is_kept(self):
        self.lookup.return_value = dict(ALBUM, cover_url="https://archive/front")
        fetched, search = self.load({"https://archive/front": "/cache/cover_disc-1.jpg"})
        search.assert_not_called()
        self.assertEqual(self.state.cover_url, "https://archive/front")

    def test_release_without_cover_url_uses_the_search(self):
        fetched, search = self.load({"https://search/cover.jpg": "/cache/cover_disc-1.jpg"})
        self.assertEqual(fetched, ["https://search/cover.jpg"])
        self.assertEqual(self.state.cover_local_path, "/cache/cover_disc-1.jpg")

if __name__ == "__main__":
    unittest.main()
