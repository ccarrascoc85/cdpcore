# Changelog

All notable changes to CDPcore are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Versioning policy (appliance-oriented):

- **MAJOR** - breaks the install/config/hardware contract or the on-disk data
  layout (operator action required to upgrade).
- **MINOR** - new operator-visible feature or capability.
- **PATCH** - bug fix, metadata, or documentation with no behavior change.

Deployed appliances track tagged releases, not the `main` branch HEAD.

## [Unreleased]

### Added

- **Play on insertion**, off by default, in Advanced playback on the system page.
  An inserted disc starts at track 1 as soon as its table of contents is read;
  titles and cover art follow. A disc already inside at power-on, after a
  backend restart or after the drive is reconnected (USB or power glitch) does
  not start by itself.
- When playback ends early, the backend log records which side failed (drive or
  audio output), the position, the reader counters and mpv's last messages.
- The listening page shows `DAC ERROR`, and the Roon extension reports it, when
  playback ended because the audio output failed. It used to be logged as a disc
  read error.
- The listening page shows `NO DRIVE`, and the Roon extension reports it, while
  no optical drive is attached.
- **Power** block at the foot of System on the system page, folded to one line
  with the state of the Raspberry Pi supply. Opened, it tells how many times the supply
  dropped since the player started, when it last did and how many of those
  were during playback. The listening page shows `LOW POWER` when the supply
  dropped during the current playback. It only reads a sensor of the board,
  from its own thread; playback is not involved.
- **Playback incidents** block at the foot of CD Drive on the system page,
  folded to one line with their number: the times the drive stalled and the times the drive
  or the DAC were lost while a disc was playing. They are what the player saw,
  not measurements; a short power supply, a damaged disc or a loose cable can
  cause them.

### Changed

- On the system page, Advanced playback is no longer a card of its own: it is
  the last folded block of CD Drive, below Playback incidents.

### Fixed

- Unplugging the optical drive, or a drive losing power, left the loaded disc on
  the display with controls that did nothing. The disc is now dropped at once
  and read again when the drive is back.
- A disc that MusicBrainz knows but the Cover Art Archive has no image for was
  shown without cover art. The iTunes search is now used for it, and it prefers
  the result that names the album and artist.
- Playback could start with the two-second reserve still empty when the drive
  was slow in its first seconds (just spun up or just reconnected), and stumble
  right after the first notes. The sound now starts once the reserve is full,
  or after 10 seconds at the latest.
- The first notes of a disc were lost on the first playback after the DAC was
  switched on or connected: a DAC changes its clock on the first stream it gets
  and mutes its output while it locks. The player now sends the DAC a moment of
  silence while the disc starts to be read, so it is locked when the music
  arrives. The start is not delayed and the audio of the disc is not touched.
- Unplugging the optical drive during playback showed read errors for a moment
  before `NO DRIVE`. A drive that is gone is no longer taken for a damaged disc:
  nothing is counted or muted.
- A read command lost on its way to the drive (cable or USB failure, no error
  code from the drive) is sent again, up to twice, before those frames are given
  up as unreadable. It used to cost about half a second of silence.
- The drive's eject button took 10 to 20 seconds to open the tray after Stop,
  because the system keeps the tray locked while a disc is inside. The tray is
  now kept unlocked, so the button opens it at once, also during playback.
- The listening page could stop updating until it was reloaded when its live
  connection went silent. It now notices within seconds and reconnects.

- Switching off or unplugging the DAC during playback left the player showing
  PLAYING in silence until Stop was pressed. Playback now stops and the status
  line shows `NO DAC`.
- Album data that arrives after the disc was removed is discarded.
- After the last track, the display could keep the last track number and title
  instead of clearing them, when a status poll noticed the end of the disc
  before the player reported it (#1).
- A status poll landing in the instant between two playback segments (track
  skip, or Play pressed right at the end of a disc) could leave the display on
  `READY` while the music played. The display now follows the player.
- Pausing in the instant a track boundary was crossed was taken for the end of
  the disc.

## [1.6.0] - 2026-10-22

### Changed

- Roon extension settings are reduced to the zone and pause/resume policy.
- The Roon extension presents itself as published by **CDPcore** instead of a
  personal account name, reports the product version (read from
  `backend/VERSION`) instead of a fixed `1.0.0`, and no longer sends an email
  address to the Roon Core. Its id is unchanged, so an existing authorization
  and the extension settings are kept.

### Added

- USB output choice on the system page when several DACs are connected,
  persisted by stable ALSA card identity in audio.conf and protected by the
  admin PIN. A single connected USB DAC is always used automatically.
- Output selection with several USB DACs no longer depends on connection order.
  At startup with several DACs and no stored choice, none is picked and the
  listening page shows `SELECT DAC` until one is chosen; when a second DAC is
  connected while one is playing, the one in use is kept and recorded as the
  choice. Unplugging the chosen DAC blocks play until it returns or another is
  chosen; it is used again as soon as it is plugged back in.
- Only sound cards that can play audio count as outputs: a capture-only USB
  device (a webcam or microphone) no longer triggers the several-DACs state.
- A status line for the Roon extension in Roon Settings -> Extensions, e.g.
  `Disc loaded · <album> · zone: <zone>`, `Playing track 3 · ...`,
  `Drive error`, or `Waiting for the CDPcore backend` when the backend is not
  reachable. It shows the configured zone, so a missing zone is visible from
  Roon. Adds the `node-roon-api-status` dependency (installed by the updater).

### Removed

- Open `POST /devices/select`; output configuration uses the admin-gated
  `/system/audio/select` and `/system/audio/forget` routes instead.
- The Roon extension's ALSA device override and unused MusicBrainz lookup toggle.
  Legacy settings files still load; these keys are dropped on the next save.

Upgrade note: a DAC choice made in Roon is not migrated. With several DACs,
choose the preferred output once on the system page.

## [1.5.0] - 2026-10-12

### Changed

- CDPcore reads CDDA through bounded SG_IO READ CD commands and streams
  s16le 44.1 kHz stereo PCM to mpv, replacing the CDDA/paranoia input.
  Natural track boundaries share one stream; explicit selections restart
  a segment. Continuous playback (the default) never pauses: it uses an
  adaptive 2-20 s lookahead and a frame walker on damaged chunks (on a
  failed frame it probes four frames ahead and treats a confirmed burst as
  unreadable without one attempt per frame). Recovery mode uses the full
  salvage ladder and frame-exact dead-band edge refinement, and playback
  waits as long as needed.
- Healthy discs start playing in about 2-3 s instead of 9-16 s: there is no
  open-time track scan and no spin-up wait inside mpv.
- Damaged samples receive per-channel C2 interpolation and mirror or silence
  gap concealment, with 8 ms fades and one guard frame on either side.
  Healthy audio remains bit-perfect. Drive retries are restored to factory
  128 on startup, stop, eject, exceptions and shutdown.
- Drive stalls are distinguished from unreadable sectors; two consecutive
  kernel-aborted reads or a start without PCM or classified media errors
  within 15 s report DRIVE ERROR.

### Added

- Segment frame counters in /status: read_errors, c2_frames, c2_available
  and active read_mode, plus a READ ERR n marker beside PLAYING.
- Collapsed Advanced playback settings on the system page, persisted in
  playback.conf: continuous/recovery read mode and mirror/silence gap
  treatment (defaults continuous + mirror), applied at the next segment.
  Live counters distinguish muted frames from C2-interpolated frames.
- Admin-gated /system/playback/config read/write and
  /system/playback/status endpoints; CDPCORE_READ_MODE development override
  and CDPCORE_CDDA_INJECT_FAIL fault injection.

### Fixed

- A scratched disc no longer stops playback. With the previous engine a
  damaged track could not be entered at all (the open-time scan and kernel
  retries held the drive); it now plays through, with unreadable frames
  concealed.
- Cover art from Cover Art Archive uses the 1200 px thumbnail (500 px and the
  original as fallbacks) instead of the original upload, which can be a scan
  of 20 MB or more that a phone browser never finishes showing. Cached covers
  larger than 2 MiB are fetched again in the smaller size when the disc
  loads.

## [1.4.0] - 2026-09-20

### Added

- README screenshots and a playback GIF of the web UI (desktop dark and
  light themes, mobile layout).
- The backend measures the drive's real CDDA read speed at disc detection
  (about 3 s of audio read with READ CD right after the 1x request) and
  exposes it as `speed_measured` in `/system/info`. The system page shows it
  as **Minimum read speed**, e.g. `4.2×`, instead of "Speed control:
  Supported" whenever the kernel merely accepted the ioctl. The reference
  HL-DT-ST GP30NB20 accepts the 1x request and reads at ~4.2x regardless.
- Persistent, bounded journal on new installs (`install.sh` drops
  `system/journald-cdpcore.conf` into `/etc/systemd/journald.conf.d/`):
  64 MiB total, 8 MiB per file, 30 days, compressed, asynchronous writes as
  before. A reboot no longer erases the log of a hardware fault. Existing
  appliances: copy the file and run `systemctl restart systemd-journald`.

### Changed

- The disc-detection log line no longer claims "Drive speed set to 1x" on
  ioctl acceptance alone; it logs `Drive minimum read speed: N.Nx`.
- README "Silent play - 1x read speed" rewritten as "Quiet play - the drive's
  minimum read speed" to match what the appliance can actually
  guarantee.

## [1.3.2] - 2026-09-18

Critical corrective release: an unreadable disc sector could take the whole
appliance down (fake PLAYING, unresponsive drive, reboot required).

### Fixed

- A cold start whose disc TOC never arrives is now reported instead of faked.
  When the optical drive stops answering while mpv opens it, the player used
  to wait out its 60 s deadline, log "Playing track N" and unpause an mpv
  with no file loaded: the UI showed PLAYING with a frozen 0:00 counter and
  no way to recover. It now tears mpv down, `POST /play` and `POST /play/{n}`
  return HTTP 503 `drive_stalled`, the state goes back to LOADED with
  `error: "drive_stalled"` in `/status`, and the status line shows
  **DRIVE ERROR**. Playback of the same disc can be retried; the error clears
  on the next play attempt or disc change.
- Drive status ioctls (media-present polls, speed set) run on their own
  two-thread pool instead of the event loop's default executor. A wedged
  drive leaves each such call stuck in uninterruptible I/O; on the shared
  pool those leaked threads starved audio-device refresh and metadata work.
- The disc monitor no longer polls `CDROM_DRIVE_STATUS` while mpv is opening
  the drive on a cold start, so the backend does not interleave status
  commands with mpv's TOC read on the same USB bridge in that window. mpv's
  own events still catch a removal there.
- The udev disc-insertion rule matches again on current Raspberry Pi OS.
  `cdrom_id` from systemd 252 no longer sets `ID_CDROM_MEDIA_CD_AUDIO`, so
  `cd-setspeed.sh` and `cd-inserted.sh` had not run since June; disc
  detection worked only through the backend's polling fallback. The rule now
  matches `ID_CDROM_MEDIA_TRACK_COUNT_AUDIO`. udev rules are not covered by
  the in-app updater: re-run `install.sh` or copy `system/99-cdrom.rules` to
  `/etc/udev/rules.d/` and reload udev.

## [1.3.1] - 2026-09-18

### Fixed

- A track selected while the player shows STARTING is now honoured. Previously
  `POST /play/{n}` issued during mpv spin-up sent a chapter seek to an IPC
  socket that had not read the TOC yet; the command was lost, playback began
  on track 1 while the UI showed the requested track, and a second tap was
  needed. The request is now queued and applied once the TOC is available.
  Only the latest request is kept: tapping 9 and then 8 during STARTING starts
  on 8.
- The progress bar no longer slides for ~1 s to catch up when the page is
  reloaded or the tab returns to the foreground. The CSS transition on the
  bar predated client-side interpolation and had become a visual lag; the bar
  now jumps to the real position immediately and still moves continuously
  during playback.

## [1.3.0] - 2026-07-31

### Added

- The status line shows **NO DAC** when a disc is loaded but no usable USB DAC
  is present, so a play blocked by the audio gate has a visible reason instead
  of appearing to do nothing.

### Fixed

- Transport commands (`/play`, `/next`, `/prev`, `/eject`) stay responsive when
  a disc is ejected during playback. mpv teardown, which can block on
  uninterruptible drive I/O, was moved off the request path so the API no
  longer hangs (deadlocks) during eject-in-playback.
- Disc detection stays reliable when the optical drive wedges on I/O; a stuck,
  uninterruptible read no longer stalls the monitor loop.
- A disc removed the instant it is recognized now reaches IDLE within the
  drive's physical settling time (~1 s) instead of up to 15 s. The monitor
  polls for removal immediately after a disc loads, rather than waiting out the
  slow idle poll interval. Other conditions (eject while stopped or during
  playback) are unchanged.
- The elapsed counter begins at 0:00 in sync with the audio on a cold start and
  ticks up in real time, instead of holding at 0 and then jumping ~1-2 s once
  playback is confirmed. Cold starts anchor the timer to mpv's real playback
  position on the first valid sample; the counter still never leads the audio.
- `POST /play` and `POST /play/{n}` re-enumerate audio devices before starting.
  A DAC unplugged since the last periodic refresh is detected immediately:
  playback is refused with a clear reason and the UI reflects the missing DAC,
  instead of mpv failing silently on a device that is gone.

## [1.2.1] - 2026-06-09

### Fixed

- `POST /play` now resumes playback from the paused position instead of
  restarting the current track from the beginning. Previously, pressing play
  after a pause reset to track 1 at elapsed 0, discarding the paused position;
  it now routes to the existing resume path when the state is `PAUSED`,
  preserving track number and elapsed time. Playing from idle/stopped and
  `POST /play/{n}` are unchanged.

## [1.2.0] - 2026-06-01

### Added

- Updater self-updates its script, one-shot unit, and sudoers metadata from
  release tarballs, with staged sudoers validation and rollback coverage.
- `CDPCORE_RELEASE_REPO` override lets operators point release checks and
  self-updates at an alternate `<owner>/<repo>` via systemd drop-ins.

### Fixed

- The post-restart extension health gate now actually rolls back on failure.
  Previously `RESTORE_READY` was cleared before `wait_service_active` ran, so
  the rollback path introduced in 1.1.2 silently no-op'd when the extension
  failed to start after an update; it now arms rollback until the extension is
  confirmed `active`.
- The updater now consumes `update_request.json` immediately after reading the
  target tag. Previously the request file persisted, so any subsequent
  `systemctl start cdpcore-update` (operator debug or maintenance, or any
  future trigger of the unit) would silently replay the last requested tag -
  including downgrades, as observed during v1.2.0 smoke validation.

## [1.1.2] - 2026-05-31

### Fixed

- Updater no longer wipes the Node extension's `node_modules` when applying a
  release whose `extension/package.json` is unchanged. The release tarball does
  not ship `node_modules`, so the previous `rsync -a --delete` removed it and
  the conditional `npm ci` did not re-create it. Snapshot, restore, and install
  rsyncs now exclude `node_modules/`; `npm ci` still runs when `package.json`
  changes.
- Updater now waits for `cdpcore-extension` to reach `active` after restart; if
  it does not, the update is treated as failed and rolled back. The failure
  path now restarts both the extension and the backend so a failed update
  leaves both services running on the previous code.

## [1.1.1] - 2026-05-28

### Changed

- Maintenance release validating the operator-initiated update path.

## [1.1.0] - 2026-05-28

### Added

- Operator-initiated appliance updater on the system management page. Updates
  are applied from the latest tagged GitHub Release through a decoupled
  one-shot executor outside the backend sandbox.

## [1.0.1] - 2026-05-28

### Added

- `VERSION` file as the single source of truth for the running version,
  exposed via `GET /health`.
- README documents PWA installability.

### Fixed

- PWA install metadata: valid web app manifest (name, id, start_url, scope,
  standalone display, corrected icon paths) plus the `application/manifest+json`
  MIME type, so the player installs as a standalone app via Add to Home Screen
  (Samsung Internet on Android, Safari on iOS).

## [1.0.0] - 2026-05-08

### Added

- Initial appliance baseline: bit-perfect CD playback (mpv + ALSA + USB DAC),
  metadata cascade (MusicBrainz / GnuDB / Cover Art Archive / iTunes), real-time
  WebSocket UI, PIN-gated system management, first-boot trust-posture setup,
  Roon zone pause/resume extension, and automatic USB DAC detection.
