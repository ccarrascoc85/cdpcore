"""
CDPcore — FastAPI backend
Exposes REST API on localhost:8000 for CD playback control.
"""
import asyncio
import concurrent.futures
import logging
import mimetypes
import os
import queue
import re
from pathlib import Path
from typing import Callable, List, Optional, TypeVar

import json
import subprocess
import threading
import time

import httpx
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import socket
import system_info
import network as net_mgr

import auth
import audio_config
import cd_reader
import metadata
import player
import playback_config
import cdda_source
import power
from state import CDState, CDPlayerState, TrackInfo, get_state

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("musicbrainzngs").setLevel(logging.WARNING)
logger = logging.getLogger("cd_player")

_T = TypeVar("_T")
_DRIVE_UNKNOWN = object()
_drive_timeout_last_log: dict[str, float] = {}
_DRIVE_TIMEOUT_LOG_INTERVAL = 30.0
_DISCID_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="discid",
)
_DISCID_READ_EXPIRY = 45.0
# Drive status ioctls (media-present polls, speed set) run here, not in the
# loop's default executor: a wedged drive leaves each call stuck in
# uninterruptible I/O, and on the shared pool those leaked threads starved
# audio-device refresh and metadata work. Bounded to 2 so a stall costs at
# most two threads; further calls simply time out as "unknown".
_DRIVE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="drive",
)


def _log_drive_warning(key: str, message: str):
    now = time.monotonic()
    last = _drive_timeout_last_log.get(key, 0.0)
    if now - last >= _DRIVE_TIMEOUT_LOG_INTERVAL:
        _drive_timeout_last_log[key] = now
        logger.warning(message)


def _log_drive_timeout(label: str, timeout: float):
    _log_drive_warning(
        label,
        f"{label} timed out after {timeout:.1f}s; drive presence unknown",
    )


async def _drive_call_async(loop: asyncio.AbstractEventLoop, label: str,
                            fn: Callable[[], _T], timeout: float = 3.0):
    try:
        return await asyncio.wait_for(loop.run_in_executor(_DRIVE_EXECUTOR, fn), timeout=timeout)
    except asyncio.TimeoutError:
        _log_drive_timeout(label, timeout)
        return _DRIVE_UNKNOWN


def _drive_call_sync(label: str, fn: Callable[[], _T], timeout: float = 3.0):
    result: queue.Queue = queue.Queue(maxsize=1)

    def _runner():
        try:
            result.put((True, fn()), block=False)
        except Exception as e:
            result.put((False, e), block=False)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    try:
        ok, value = result.get(timeout=timeout)
    except queue.Empty:
        _log_drive_timeout(label, timeout)
        return _DRIVE_UNKNOWN
    if ok:
        return value
    raise value


def _read_version() -> str:
    try:
        return (Path(__file__).parent / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0"


__version__ = _read_version()
_CACHE_DIR = Path(os.environ.get("CD_CACHE_DIR", "/var/cache/cd-player"))
_UPDATE_REQUEST_FILE = _CACHE_DIR / "update_request.json"
_UPDATE_STATUS_FILE = _CACHE_DIR / "update_status.json"
_DEFAULT_RELEASE_REPO = "ccarrascoc85/cdpcore"


def _release_repo_from_env() -> str:
    repo = os.environ.get("CDPCORE_RELEASE_REPO") or _DEFAULT_RELEASE_REPO
    if "/" not in repo or not re.fullmatch(r"[A-Za-z0-9._/-]+", repo):
        logging.getLogger("cd_player").warning(
            f"Invalid CDPCORE_RELEASE_REPO={repo!r}; using {_DEFAULT_RELEASE_REPO}"
        )
        return _DEFAULT_RELEASE_REPO
    return repo


_RELEASE_REPO = _release_repo_from_env()
_LATEST_RELEASE_URL = f"https://api.github.com/repos/{_RELEASE_REPO}/releases/latest"

app = FastAPI(title="CDPcore Backend", version=__version__)
mimetypes.add_type("application/manifest+json", ".webmanifest")
app.mount("/favicon", StaticFiles(directory="favicon"), name="favicon")


@app.exception_handler(ValueError)
def _value_error_handler(request: Request, exc: ValueError):
    """Map validator ValueErrors (network.py shape checks, etc.) to 400.
    Keeps API handlers free of per-call try/except boilerplate."""
    return JSONResponse(status_code=400, content={"detail": str(exc)})


# ---------------------------------------------------------------------------
# Security headers
# ---------------------------------------------------------------------------
# Defensive headers applied to every response. Kept narrow on purpose:
# the appliance UI uses inline scripts and styles; making CSP stricter would
# require refactoring the HTML files. The headers below close the easy holes
# (clickjacking, MIME sniffing, referrer leakage) without breaking the UI.
# Cover art comes from third-party HTTPS hosts (Cover Art Archive, iTunes),
# so img-src must allow `https:`.
_CSP = (
    "default-src 'self'; "
    "img-src 'self' data: https:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; "
    "connect-src 'self' ws: wss:; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = _CSP
    return response


def _verify_same_origin(request: Request) -> None:
    """Reject cross-origin browser POSTs to the most sensitive admin endpoints.

    Defense in depth alongside SameSite=Strict cookies. The session cookie
    already prevents cookie-bearing cross-origin POSTs from succeeding;
    this check protects the *cookie-less* sensitive endpoints — /admin/unlock
    (sets the cookie) and /admin/setup (one-shot first-boot) — from being
    invoked by a malicious page on the LAN.

    Browsers always send Origin (and usually Referer) on cross-origin POST.
    CLI tools (curl, the appliance's own tooling) typically don't. The
    contract: if Origin or Referer is present and doesn't match the Host
    the request was made to, reject. If neither is present, allow — that
    pattern matches CLI/script use, which is appliance-friendly and the
    primary defense for those callers is local network reachability anyway.
    """
    from urllib.parse import urlparse
    host = (request.headers.get("host") or "").strip().lower()
    if not host:
        return
    for header in ("origin", "referer"):
        raw = (request.headers.get(header) or "").strip()
        if not raw:
            continue
        try:
            netloc = urlparse(raw).netloc.lower()
        except Exception:
            raise HTTPException(status_code=403, detail=f"invalid_{header}")
        if netloc and netloc != host:
            raise HTTPException(status_code=403, detail="cross_origin_forbidden")
        # Origin is the strongest signal; if present and matches, accept and
        # don't second-guess via Referer (which may be omitted by policy).
        if header == "origin":
            return

_alsa_devices: List[dict] = []
_audio_snapshot: dict = {}  # last-broadcast audio summary; used for change-detection
_audio_lock = threading.Lock()
_event_loop: asyncio.AbstractEventLoop | None = None  # set at startup; used by non-async threads


def _compute_audio_state(devices: list, alsa_device: str) -> str:
    """Classify current audio situation for the UI."""
    if not devices:
        return "device_missing"
    usb = [d for d in devices if d.get("is_usb")]
    if len(usb) == 1:
        return "usb_single"
    if len(usb) > 1:
        return "usb_multiple"
    return "no_usb"


def _refresh_audio_devices(reason: str = "manual", *, select_card_id: str | None = None,
                           forget_preferred: bool = False) -> dict:
    """Central entry point for all audio device refresh operations.

    Updates _alsa_devices, selects the best available device, updates
    state.audio_state, and triggers a WebSocket broadcast when the
    audio snapshot changes. Safe to call from any thread or async context.
    """
    global _alsa_devices, _audio_snapshot

    should_broadcast = False
    with _audio_lock:
        state = get_state()
        prev_device = state.alsa_device
        prev_audio_state = state.audio_state

        new_devices = cd_reader.enumerate_alsa_devices()
        usb_devices = [d for d in new_devices if d.get("is_usb")]
        if select_card_id is not None:
            matches = [d for d in usb_devices if d.get("card_id") == select_card_id]
            if len(matches) != 1:
                raise HTTPException(status_code=400, detail="Unknown or ambiguous USB card")
            audio_config.set_preferred(matches[0])
        elif forget_preferred:
            audio_config.clear_preferred()
        preferred = audio_config.get_preferred()
        _alsa_devices = new_devices
        device_ids = {d["id"] for d in new_devices}
        selection_reason = "no_usb"

        if len(usb_devices) == 1:
            state.alsa_device = usb_devices[0]["id"]
            state.audio_state = "usb_single"
            selection_reason = "usb_single"
        elif len(usb_devices) == 0:
            if state.alsa_device not in device_ids and new_devices:
                state.alsa_device = new_devices[0]["id"]
            state.audio_state = "no_usb" if new_devices else "device_missing"
        else:
            matches = []
            if preferred:
                if preferred.get("usb_id"):
                    matches = [d for d in usb_devices
                               if d.get("card_id") == preferred["card_id"]
                               and d.get("usb_id") == preferred["usb_id"]]
                if not matches:
                    matches = [d for d in usb_devices
                               if d.get("card_id") == preferred["card_id"]]
            usb_by_id = {d["id"]: d for d in usb_devices}
            # The current output counts only if it was a valid USB selection
            # in the previous refresh. At startup it is the internal placeholder,
            # so with several DACs and no stored preference nothing is chosen:
            # USB enumeration order at boot is not stable, and picking the first
            # DAC found would be arbitrary.
            was_valid = (prev_device in usb_by_id
                         and prev_audio_state in ("usb_single", "usb_multiple"))
            if len(matches) == 1:
                state.alsa_device = matches[0]["id"]
                selection_reason = "preferred"
            elif was_valid:
                selection_reason = "kept_current"
                if preferred is None and prev_audio_state == "usb_single" and not forget_preferred:
                    # A second DAC was connected while one was in use: keep
                    # what was playing and record it, so the choice no longer
                    # depends on connection order.
                    audio_config.set_preferred(usb_by_id[prev_device])
                    selection_reason = "adopted_single"
            else:
                state.alsa_device = ""
                selection_reason = "no_valid_usb_selection"
            state.audio_state = "usb_multiple"

        for d in new_devices:
            d["auto_selected"] = d["id"] == state.alsa_device

        if (prev_audio_state in ("usb_single", "usb_multiple") and prev_device
                and prev_device not in device_ids):
            power.note("dac_disconnections")

        if state.alsa_device != prev_device:
            logger.info(f"[audio] device {prev_device!r} -> {state.alsa_device!r} "
                        f"(reason={reason}, policy={selection_reason})")

        snapshot = {
            "alsa_device": state.alsa_device,
            "audio_state": state.audio_state,
            "device_count": len(new_devices),
        }
        if snapshot != _audio_snapshot:
            _audio_snapshot = snapshot
            should_broadcast = True

    if should_broadcast:
        logger.info(f"[audio] snapshot: {snapshot} (reason={reason})")
        _schedule_broadcast()

    # mpv does not exit when its output device disappears: it stays "playing",
    # silent, and the reader stalls behind it. Stop the segment ourselves.
    output = player.active_output()
    if output and output not in device_ids:
        logger.error("Audio output %s disappeared during playback; playback stopped", output)
        player.stop()
        state.state = CDState.LOADED if state.disc_id else CDState.IDLE
        state.elapsed = 0
        state.buffering = False
        state.track_number = 0
        state.track_title = None
        _schedule_broadcast()

    return snapshot


async def _audio_reconciliation_loop():
    """Slow background reconciliation: catches missed udev events and
    backend-restarts-with-DAC-already-connected scenarios."""
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(30)
        try:
            await loop.run_in_executor(None, _refresh_audio_devices, "reconciliation")
        except Exception as e:
            logger.warning(f"[audio] reconciliation error: {e}")

# ---------------------------------------------------------------------------
# WebSocket broadcast
# ---------------------------------------------------------------------------

_ws_clients: set = set()


async def _close_quietly(ws):
    try:
        await asyncio.wait_for(ws.close(), timeout=1.5)
    except Exception:
        pass


async def _broadcast(data: dict):
    """Send a state snapshot to all connected WebSocket clients.

    Sends concurrently with a per-client timeout: a half-open client (TCP alive
    but peer not reading) must never block the caller. Without the timeout, a
    stale browser tab could stall a send for the full TCP timeout (~15 s),
    freezing whatever awaited the broadcast — e.g. the disc monitor right after
    a detection, which then could not poll for removal. Slow/dead clients are
    reaped so subsequent broadcasts stay fast.
    """
    if not _ws_clients:
        return
    msg = json.dumps(data)
    dead = set()

    async def _send(ws):
        try:
            await asyncio.wait_for(ws.send_text(msg), timeout=1.5)
        except Exception:
            dead.add(ws)

    await asyncio.gather(*(_send(ws) for ws in list(_ws_clients)))
    _ws_clients.difference_update(dead)  # in-place — avoids UnboundLocalError from -= reassignment
    for ws in dead:
        # Close it, so the page notices and reconnects instead of waiting on a
        # socket that will never be written to again.
        asyncio.ensure_future(_close_quietly(ws))


async def _broadcast_state():
    state = get_state()
    _sync_player_status(state)
    await _broadcast(state.to_status_dict())


def _schedule_broadcast():
    """Schedule a state broadcast from a non-async context (e.g. player thread)."""
    if _event_loop is not None:
        asyncio.run_coroutine_threadsafe(_broadcast_state(), _event_loop)


async def _state_broadcaster():
    """Push state to WS clients every second — handles elapsed-time updates."""
    while True:
        await asyncio.sleep(1)
        if _ws_clients:
            try:
                await _broadcast_state()
            except Exception as e:
                logger.error(f"State broadcaster error: {e}")


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    _ws_clients.add(websocket)
    try:
        # Send current state immediately on connect
        state = get_state()
        _sync_player_status(state)
        await websocket.send_text(json.dumps(state.to_status_dict()))
        async for _ in websocket.iter_text():
            pass  # clients send nothing; loop keeps connection alive
    except WebSocketDisconnect:
        pass
    finally:
        _ws_clients.discard(websocket)


@app.on_event("startup")
async def startup():
    global _event_loop
    _event_loop = asyncio.get_running_loop()
    await _event_loop.run_in_executor(None, _refresh_audio_devices, "startup")
    # Watches the supply from its own thread; reads the state, changes nothing.
    power.start(lambda: get_state().state.value)

    # Admin auth status (first-boot welcome handles setup; no auto-init)
    if auth.setup_required():
        logger.info("Admin auth: first-boot setup pending (welcome at /setup)")
    else:
        logger.info(f"Admin auth mode: {auth.get_mode()}")

    # Register callbacks
    player.setup_player(_on_track_end, _on_disc_error)
    # A previous unclean exit may have left the drive's retry page changed.
    await _drive_call_async(_event_loop, "restore factory CDDA retries",
                            cdda_source.restore_factory_retry, timeout=6.0)

    # Start background tasks
    asyncio.create_task(_disc_monitor())
    asyncio.create_task(_state_broadcaster())
    asyncio.create_task(_audio_reconciliation_loop())


@app.on_event("shutdown")
async def shutdown():
    await asyncio.get_running_loop().run_in_executor(None, player.shutdown)


# ---------------------------------------------------------------------------
# Auto-advance callback (called from player monitor thread when track ends)
# ---------------------------------------------------------------------------

# How long a drive must have been attached and watched before an empty reading
# from it arms play on insertion. The reference drives identify a disc 10-16 s
# after they are attached.
AUTOPLAY_DRIVE_SETTLE_SECONDS = 30.0


def _monotonic() -> float:
    return time.monotonic()


async def _disc_monitor():
    """
    Background task: polls the optical drive to detect disc changes.

    Handles three cases:
      - Service started with disc already in drive  (startup detection)
      - Disc ejected while service is running       (reset state)
      - New disc inserted / disc swapped            (load new metadata)

    Udev media-change events are the primary insert/eject signal. This loop is
    the fallback for missed events, startup detection, and state reconciliation.
    Keep both paths idempotent: udev may load metadata before this loop polls.
    """
    await asyncio.sleep(2)          # let uvicorn finish binding
    loop = asyncio.get_running_loop()
    last_id: Optional[str] = None   # None = no disc / unknown
    # Autoplay needs a real insertion: the drive was seen empty since the last
    # load. A disc already inside at startup, or one detected again after a read
    # error, never starts by itself.
    seen_empty = False
    # A drive that has just been attached (power-on, USB or power glitch, replug)
    # can report "no disc" for some seconds with a disc inside, and a drive being
    # detached does the same on its way out. Neither is an insertion: an empty
    # reading only counts once the same drive has been watched for a while, and
    # is forgotten if the drive turns out to have been re-attached.
    drive_token: object = _DRIVE_UNKNOWN     # not looked at yet
    drive_since = _monotonic()

    # Once this drive has read a disc it has settled: from then on an empty
    # reading is a real removal, whatever the time since it was attached.
    drive_read_disc = False

    def empty_counts() -> bool:
        return drive_read_disc or _monotonic() - drive_since >= AUTOPLAY_DRIVE_SETTLE_SECONDS
    pending_read: Optional[asyncio.Future] = None
    pending_read_started: Optional[float] = None
    pending_read_timeout_logged = False
    abandoned_disc_reads: set[asyncio.Future] = set()

    while True:
        try:
            state = get_state()

            token = cd_reader.drive_instance()
            if token != drive_token:
                known = drive_token is not _DRIVE_UNKNOWN
                drive_token, drive_since, seen_empty = token, _monotonic(), False
                drive_read_disc = False
                state.drive_present = token is not None
                if known:
                    # The drive went away or another one took its place. Whatever
                    # was loaded belongs to a drive that is no longer there: drop
                    # it at once, so the display never shows a disc that cannot
                    # be played or ejected. A disc in the new drive is read again
                    # as one that was already inside.
                    logger.info("Optical drive %s", "connected" if token else "disconnected")
                    if token is None:
                        power.note("drive_disconnections")
                    busy = player.drive_busy()
                    state.reset()
                    last_id = None
                    await _broadcast_state()
                    if busy:
                        try:
                            await loop.run_in_executor(None, player.stop)
                        except Exception as e:
                            logger.warning(f"Stop after drive change failed: {e}")
                elif token is None:
                    logger.info("No optical drive connected")
                    await _broadcast_state()
            if token is None:
                await asyncio.sleep(1)
                continue

            # Resync: a disc-error (stall watchdog), /eject, or /cd/ejected can
            # reset the state to IDLE without this loop knowing. Clear last_id so
            # a reinserted disc is re-detected via read_disc_id, instead of
            # polling presence on a phantom disc forever.
            if last_id is not None and state.state == CDState.IDLE:
                last_id = None

            if state.loading:
                await asyncio.sleep(3)
                continue

            # When mpv holds the drive, discid.read() would compete with audio
            # reads.  Use CDROM_DRIVE_STATUS ioctl instead — no data read,
            # safe during playback — to detect disc removal while drive is busy.
            # Fast removal detection whenever a disc is known — works while
            # playing (drive_busy) AND while stopped. Uses the lightweight
            # CDROM_DRIVE_STATUS ioctl, not a TOC read, so going to IDLE is
            # immediate in both states. read_disc_id below only runs to identify
            # a newly inserted disc (last_id is None).
            if last_id is not None:
                if player.cold_start_pending():
                    # mpv is opening the drive and reading the TOC. Don't
                    # interleave CDROM_DRIVE_STATUS with that on the same USB
                    # bridge; mpv's own events catch a removal in this window.
                    await asyncio.sleep(1)
                    continue
                try:
                    present = await _drive_call_async(
                        loop, "disc monitor media-present ioctl",
                        # 1s, not 2s: a settled drive answers in <50ms; the only
                        # time this blocks is while the eject mechanism is moving,
                        # and a shorter timeout catches "absent" sooner once it
                        # settles (cuts the worst-case eject->IDLE latency).
                        cd_reader.disc_media_present, timeout=1.0,
                    )
                except Exception as e:
                    logger.debug(f"Disc media-present poll error: {e}")
                    present = _DRIVE_UNKNOWN
                if present is _DRIVE_UNKNOWN:
                    # Transient during a physical eject (drive settling) — retry
                    # quickly so removal is caught as soon as it resolves, rather
                    # than stalling the transition to IDLE for a few seconds.
                    logger.debug("Disc media-present unknown; retrying soon")
                    await asyncio.sleep(0.5)
                    continue
                if not present:
                    logger.info("Disc removed (ioctl)")
                    seen_empty = empty_counts()
                    # Reset state and broadcast before stopping mpv — player.stop()
                    # blocks up to 3 s waiting for the process; doing it in an
                    # executor keeps the event loop (and WS broadcast) responsive.
                    get_state().reset()
                    last_id = None
                    await _broadcast_state()
                    if player.drive_busy():
                        await loop.run_in_executor(None, player.stop)
                    await asyncio.sleep(1)
                    continue
                # Keep the tray unlocked so the drive's eject button works at once.
                try:
                    await _drive_call_async(
                        loop, "disc monitor tray unlock",
                        cdda_source.allow_removal, timeout=1.0,
                    )
                except Exception as e:
                    logger.debug(f"Tray unlock error: {e}")
                # Disc still present: no TOC re-read needed. Poll fast (500 ms)
                # when stopped (the ioctl is the only removal signal then) so an
                # eject reaches IDLE near the drive's physical settling floor;
                # slower when playing, where mpv events also catch removal.
                await asyncio.sleep(0.5 if not player.drive_busy() else 3)
                continue

            # Gate: when no disc is currently known, check drive readiness via
            # ioctl before attempting a physical TOC read.  discid.read() competes
            # with the drive's spin-up motor when the disc is still accelerating;
            # waiting for CDS_DISC_OK avoids unnecessary seeks and failed reads.
            if last_id is None:
                try:
                    drv = await _drive_call_async(
                        loop, "disc monitor raw-drive-status ioctl",
                        cd_reader.raw_drive_status, timeout=2.0,
                    )
                except asyncio.TimeoutError:
                    drv = _DRIVE_UNKNOWN
                except Exception as e:
                    logger.debug(f"Drive status poll error: {e}")
                    drv = _DRIVE_UNKNOWN
                if drv is _DRIVE_UNKNOWN:
                    await asyncio.sleep(3)
                    continue
                if drv == 3:        # CDS_DRIVE_NOT_READY — spinning up, no TOC read yet
                    await asyncio.sleep(2)
                    continue
                elif drv in (1, 2): # CDS_NO_DISC / CDS_TRAY_OPEN — confirmed empty
                    seen_empty = seen_empty or empty_counts()
                    await asyncio.sleep(5)
                    continue
                # drv == 4 (CDS_DISC_OK) or 0 (unknown) → proceed to read_disc_id()

            if pending_read is None:
                if len(abandoned_disc_reads) >= 2:
                    _log_drive_warning(
                        "disc monitor two wedged reads",
                        "two disc reads wedged; detection paused until drive resets",
                    )
                    await asyncio.sleep(3)
                    continue
                pending_read = loop.run_in_executor(_DISCID_EXECUTOR, cd_reader.read_disc_id)
                pending_read_started = time.monotonic()
                pending_read_timeout_logged = False
            try:
                current_id = await asyncio.wait_for(
                    asyncio.shield(pending_read),
                    timeout=5.0,
                )
                pending_read = None
                pending_read_started = None
                pending_read_timeout_logged = False
            except asyncio.TimeoutError:
                read_age = (
                    time.monotonic() - pending_read_started
                    if pending_read_started is not None else 0.0
                )
                if read_age > _DISCID_READ_EXPIRY:
                    abandoned = pending_read
                    abandoned_disc_reads.add(abandoned)
                    abandoned.add_done_callback(abandoned_disc_reads.discard)
                    pending_read = None
                    pending_read_started = None
                    pending_read_timeout_logged = False
                    _log_drive_warning(
                        "disc monitor abandon stuck read",
                        "abandoning stuck disc read after 45s; drive may be wedged - will retry with a fresh read",
                    )
                    if len(abandoned_disc_reads) >= 2:
                        _log_drive_warning(
                            "disc monitor two wedged reads",
                            "two disc reads wedged; detection paused until drive resets",
                        )
                    await asyncio.sleep(3)
                    continue
                if not pending_read_timeout_logged:
                    _log_drive_timeout("disc monitor read_disc_id still in progress", 5.0)
                    pending_read_timeout_logged = True
                await asyncio.sleep(3)
                continue
            except Exception as e:
                pending_read = None
                pending_read_started = None
                pending_read_timeout_logged = False
                logger.debug(f"Disc poll error: {e}")
                current_id = None

            if current_id and current_id != last_id:
                # New disc (or first detection at startup).
                # Re-check audio devices: DAC may have been connected after startup.
                await loop.run_in_executor(None, _refresh_audio_devices, "disc_insert")

                logger.info(f"Disc {'detected at startup' if last_id is None else 'swapped'}: {current_id}")
                speed_ok = await _drive_call_async(
                    loop, "disc monitor set_drive_speed",
                    lambda: cd_reader.set_drive_speed(1), timeout=3.0,
                )
                if speed_ok is _DRIVE_UNKNOWN:
                    speed_ok = False
                if not speed_ok:
                    logger.warning("Drive does not support CDROM_SELECT_SPEED (1x request refused)")
                # Acceptance of the ioctl says nothing about what the drive
                # does; measure the lowest speed it actually reads at.
                measured = await _drive_call_async(
                    loop, "disc monitor measure_read_speed",
                    cd_reader.measure_read_speed, timeout=25.0,
                )
                if measured is _DRIVE_UNKNOWN or measured is None:
                    cd_reader.drive_speed_measured = None
                    logger.warning("Drive minimum read speed: not measured")
                else:
                    logger.info(f"Drive minimum read speed: {measured:.1f}x")
                if last_id is not None:
                    # Swap: stop any current playback before loading new disc
                    try:
                        await loop.run_in_executor(None, player.stop)
                    except Exception as e:
                        logger.warning(f"Stop before disc swap failed: {e}")
                state.state = CDState.LOADED
                state.loading = True
                inserted, seen_empty = seen_empty, False
                await _load_disc_metadata(
                    autoplay=inserted and playback_config.get_settings()["autoplay"])
                state.loading = False
                last_id = current_id
                drive_read_disc = True
                await _broadcast_state()
                # Hand straight to the fast media-present poll at the top of the
                # loop instead of falling through to the slow bottom sleep. Without
                # this, a disc removed the instant it's recognized isn't noticed
                # until the next iteration, adding up to 15 s before reaching IDLE.
                # The top-of-loop branch self-paces (0.5 s stopped / 3 s playing).
                continue

            elif not current_id and last_id is not None:
                # Disc removed
                logger.info("Disc removed")
                try:
                    await loop.run_in_executor(None, player.stop)
                except Exception as e:
                    logger.warning(f"Stop on disc removal failed: {e}")
                state.reset()
                last_id = None
                await _broadcast_state()

        except Exception as e:
            logger.error(f"Disc monitor unexpected error: {e}")

        # Reached only with no disc known: a loaded disc always hands off to the
        # media-present branch above (which self-paces and continues), so control
        # never falls through here while last_id is set. 5 s idle poll; the ioctl
        # gate above handles the NOT_READY / spinning-up fast-path.
        await asyncio.sleep(5)


def _on_disc_error():
    """Called by player monitor thread when a segment ends early (ejection, read
    failure, audio output failure)."""
    state = get_state()
    status = player.get_player_status()
    audio_failed = status.get("stop_cause") == "audio_output"
    if status.get("error") == "drive_stalled":
        _mark_drive_stalled(state)
        return
    try:
        player.stop()
    except Exception:
        pass
    # Distinguish read error (disc still present) from ejection (disc gone).
    # If the disc is still in the drive, return to LOADED — metadata is intact
    # and the user can press Play again without re-inserting.
    # If the disc is gone, do a full reset to IDLE.
    try:
        still_present = _drive_call_sync(
            "disc error media-present ioctl",
            cd_reader.disc_media_present, timeout=2.0,
        )
    except Exception:
        still_present = False
    if still_present is True:
        logger.info("%s — disc still present, returning to LOADED",
                    "Audio output error" if audio_failed else "Playback ended early")
        state.state        = CDState.LOADED
        state.elapsed      = 0
        state.buffering    = False
        state.track_number = 0
        state.track_title  = None
        if audio_failed:
            state.error = "audio_output"
    else:
        if still_present is _DRIVE_UNKNOWN:
            logger.warning("Disc presence unknown after read error; resetting to IDLE")
        else:
            logger.info("Disc error — disc removed, resetting to IDLE")
        state.reset()
    _schedule_broadcast()


def _on_track_end(finished_track: int):
    """
    Called by the player when a track ends.

    Mid-disc the segment keeps playing, so only the state moves on to the next
    track. At the end of the disc the player has already stopped by the time
    this runs.

    The state itself is not a reliable guide here: a status poll that sees the
    stopped player first has already moved PLAYING to LOADED, and the end of the
    disc must still be recorded.
    """
    state = get_state()
    if state.state == CDState.IDLE:
        return                      # disc removed or ejected meanwhile
    ps = player.get_player_status()
    if ps.get("state") != "stop":
        next_num = int(ps.get("song", 0)) + 1
        logger.info(f"Track {finished_track} ended -> now on track {next_num}")
        state.track_number = next_num
        track = next((t for t in state.tracks if t.number == next_num), None)
        state.track_title = track.title if track else f"Track {next_num}"
        state.elapsed = 0
    else:
        logger.info("End of disc reached")
        state.state = CDState.LOADED
        state.track_number = 0
        state.track_title = None
        state.elapsed = 0
    _schedule_broadcast()


# ---------------------------------------------------------------------------
# Status & tracks
# ---------------------------------------------------------------------------

@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(Path(__file__).parent / "favicon" / "favicon.ico")


@app.get("/", response_class=HTMLResponse)
def ui():
    return FileResponse(
        Path(__file__).parent / "ui.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/status")
def get_status():
    state = get_state()
    _sync_player_status(state)
    return state.to_status_dict()


@app.get("/tracks")
def get_tracks():
    state = get_state()
    return [
        {"number": t.number, "title": t.title, "duration": t.duration}
        for t in state.tracks
    ]


def _sync_player_status(state: CDPlayerState):
    """Sync elapsed time and state from the subprocess player."""
    state.power_warning = power.playback_warning()
    if state.state == CDState.IDLE:
        return

    ps = player.get_player_status()
    if state.state == CDState.LOADED:
        if ps.get("state", "stop") == "stop":
            return
        # The player is running although the state says stopped: a status poll
        # or the end-of-disc callback landed between the two steps of a
        # transport command and moved the state back. The player is the truth.
        number = int(ps.get("song", 0)) + 1
        if number != state.track_number:
            state.track_number = number
            track = next((t for t in state.tracks if t.number == number), None)
            state.track_title = track.title if track else f"Track {number}"
        state.state = CDState.PLAYING   # refined to PAUSED below
    state.read_errors = int(ps.get("read_errors", 0))
    state.c2_frames = int(ps.get("c2_frames", 0))
    state.c2_available = ps.get("c2_available")
    state.read_mode = ps.get("read_mode", "continuous")
    state.buffering = ps.get("buffering", False)
    state.elapsed = int(float(ps.get("elapsed", 0)))

    # Sync state in case playback ended between polls
    ps_state = ps.get("state", "stop")
    if ps_state == "play":
        state.state = CDState.PLAYING
    elif ps_state == "pause":
        state.state = CDState.PAUSED
    elif ps_state == "stop" and state.state == CDState.PLAYING:
        state.state = CDState.LOADED

    # Physical audio track numbers can have gaps where data tracks are omitted.
    track = next((t for t in state.tracks if t.number == state.track_number), None)
    if track:
        state.duration = track.duration


def _playback_device_ready() -> tuple[bool, str]:
    """Verify that the selected audio device is usable before launching mpv."""
    with _audio_lock:
        state = get_state()
        audio_state = state.audio_state
        alsa_device = state.alsa_device
        device_ids = {d["id"] for d in _alsa_devices if d.get("is_usb")}

    if audio_state == "device_missing":
        return False, "audio_device_missing"
    if audio_state == "no_usb":
        return False, "audio_no_usb_dac"
    if audio_state == "usb_multiple" and alsa_device not in device_ids:
        return False, "audio_device_ambiguous"
    return True, ""


def _mark_drive_stalled(state) -> None:
    """Cold start failed because the drive stopped answering: back to LOADED
    (the disc and metadata are still there) with a visible error reason."""
    state.state        = CDState.LOADED
    state.elapsed      = 0
    state.track_number = 0
    state.track_title  = None
    state.buffering    = False
    state.error        = "drive_stalled"
    power.note("drive_stalls")
    logger.error("Playback refused: optical drive stalled (drive_stalled)")
    _schedule_broadcast()


# ---------------------------------------------------------------------------
# Playback controls
# ---------------------------------------------------------------------------

@app.post("/play")
def play_from_start():
    state = get_state()
    if state.state == CDState.IDLE:
        raise HTTPException(status_code=409, detail="No disc loaded")
    # Re-enumerate devices now: a DAC unplugged since the last periodic refresh
    # would otherwise leave a stale audio_state, letting the gate pass and mpv
    # fail silently on a vanished device. This also broadcasts the fresh state
    # so the UI shows "NO DAC" instead of appearing to do nothing.
    _refresh_audio_devices("play")
    ready, reason = _playback_device_ready()
    if not ready:
        raise HTTPException(status_code=409, detail=reason)
    try:
        if state.state == CDState.PAUSED:
            player.resume()
            state.state = CDState.PLAYING
            _schedule_broadcast()
            return {"ok": True}

        # Set state before calling play() — play() blocks during mpv spin-up
        # so polls during that window must already show the correct track.
        state.state        = CDState.PLAYING
        state.track_number = 1
        state.elapsed      = 0
        state.error        = None
        if state.tracks:
            state.track_title = state.tracks[0].title
        player.play(1, len(state.tracks), alsa_device=state.alsa_device)
        _schedule_broadcast()
        return {"ok": True}
    except player.DriveStallError:
        _mark_drive_stalled(state)
        raise HTTPException(status_code=503, detail="drive_stalled")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/play/{track_number}")
def play_track(track_number: int):
    state = get_state()
    if state.state == CDState.IDLE:
        raise HTTPException(status_code=409, detail="No disc loaded")
    if state.tracks and not (1 <= track_number <= len(state.tracks)):
        raise HTTPException(status_code=400, detail=f"Track {track_number} out of range")
    # Re-enumerate devices now (see /play): avoids a stale audio_state letting a
    # vanished DAC through, and broadcasts so the UI can surface "NO DAC".
    _refresh_audio_devices("play")
    ready, reason = _playback_device_ready()
    if not ready:
        raise HTTPException(status_code=409, detail=reason)
    try:
        # Set state before calling play() — play() blocks during mpv spin-up
        # so polls during that window must already show the correct track.
        state.state        = CDState.PLAYING
        state.track_number = track_number
        state.elapsed      = 0
        state.error        = None
        if state.tracks and 1 <= track_number <= len(state.tracks):
            state.track_title = state.tracks[track_number - 1].title
        player.play(track_number, len(state.tracks), alsa_device=state.alsa_device)
        _schedule_broadcast()
        return {"ok": True}
    except player.DriveStallError:
        _mark_drive_stalled(state)
        raise HTTPException(status_code=503, detail="drive_stalled")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/pause")
def pause():
    state = get_state()
    if state.state not in (CDState.PLAYING, CDState.PAUSED):
        raise HTTPException(status_code=409, detail="Not playing")
    try:
        player.pause_toggle()
        state.state = CDState.PAUSED if state.state == CDState.PLAYING else CDState.PLAYING
        _schedule_broadcast()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/stop")
def stop():
    state = get_state()
    if state.state == CDState.IDLE:
        return {"ok": True}
    try:
        player.stop()
        state.state   = CDState.LOADED if state.disc_id else CDState.IDLE
        state.elapsed = 0
        _schedule_broadcast()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/next")
def next_track():
    state = get_state()
    if state.state not in (CDState.PLAYING, CDState.PAUSED):
        raise HTTPException(status_code=409, detail="Not playing")
    try:
        player.next_track()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/prev")
def prev_track():
    state = get_state()
    if state.state not in (CDState.PLAYING, CDState.PAUSED):
        raise HTTPException(status_code=409, detail="Not playing")
    try:
        player.prev_track(alsa_device=state.alsa_device)
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/eject")
def eject():
    state = get_state()
    try:
        player.eject()
        state.reset()
        _schedule_broadcast()
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# CD insertion / ejection (udev triggers)
# ---------------------------------------------------------------------------

@app.post("/cd/inserted")
async def cd_inserted(background_tasks: BackgroundTasks):
    state = get_state()
    logger.info("CD insertion event received")
    state.state = CDState.LOADED
    background_tasks.add_task(_load_disc_metadata)
    return {"ok": True, "message": "Metadata lookup started"}


@app.post("/cd/ejected")
async def cd_ejected():
    state = get_state()
    logger.info("CD ejection event received")
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, player.stop)
    except Exception:
        pass
    state.reset()
    return {"ok": True}


def _autoplay():
    """Start an inserted disc through the same path and checks as /play."""
    if get_state().state != CDState.LOADED:
        return                      # the user already acted, or the disc is gone
    try:
        play_from_start()
        logger.info("Autoplay: disc started")
    except HTTPException as exc:
        logger.warning("Autoplay: not started (%s)", exc.detail)
    except Exception:
        logger.exception("Autoplay: failed")


async def _itunes_cover(state, disc_id, loop):
    """Cover art from the iTunes search (free, no key needed), cached like any other."""
    itunes_url = await loop.run_in_executor(
        None, metadata.fetch_itunes_cover_url, state.artist, state.album
    )
    if itunes_url and state.disc_id == disc_id:
        state.cover_url = itunes_url
        local = await loop.run_in_executor(
            None, metadata.fetch_and_cache_cover, itunes_url, disc_id
        )
        if local and state.disc_id == disc_id:
            state.cover_local_path = str(local)


async def _load_disc_metadata(autoplay: bool = False):
    """Background task: read TOC + MusicBrainz lookup + cache cover art.

    With autoplay, playback starts as soon as the drive work here is done;
    titles and cover arrive while the first track is already playing.
    """
    state = get_state()
    state.read_errors = state.c2_frames = 0
    state.c2_available = None
    state.loading = True
    loop  = asyncio.get_running_loop()

    # Single disc read — returns disc_id, toc, and cddb_info in one pass
    try:
        disc_full = await _drive_call_async(
            loop, "disc metadata read_disc_full",
            cd_reader.read_disc_full, timeout=30.0,
        )
    except Exception as e:
        logger.error(f"Disc metadata read failed: {e}")
        state.loading = False
        return
    if disc_full is _DRIVE_UNKNOWN:
        logger.warning("Disc metadata read timed out; leaving state unchanged")
        state.loading = False
        return
    disc_id, toc, cddb_info = disc_full
    try:
        capability = await _drive_call_async(loop, "disc-load C2 probe",
                                             player.prepare_disc, timeout=10.0)
        state.c2_available = None if capability is _DRIVE_UNKNOWN else capability
    except Exception as exc:
        state.c2_available = None
        logger.info("Disc-load C2 probe unavailable: %s", exc)

    if autoplay and toc:
        state.disc_id = disc_id or "unknown"
        state.tracks = [TrackInfo(n, f"Track {n}", d) for n, d in toc]
        state.loading = False
        loop.run_in_executor(None, _autoplay)

    if not disc_id:
        logger.error("Could not read disc ID; proceeding without metadata")
        state.disc_id = "unknown"
        state.tracks = [TrackInfo(n, f"Track {n}", d) for n, d in toc]
        state.loading = False
        return

    state.disc_id = disc_id

    # MusicBrainz lookup
    mb_data = await loop.run_in_executor(None, metadata.lookup_disc, disc_id)
    if state.disc_id != disc_id:
        logger.info("Disc removed during metadata lookup; result discarded")
        state.loading = False
        return
    if mb_data:
        state.album     = mb_data.get("album", "Unknown Album")
        state.artist    = mb_data.get("artist", "Unknown Artist")
        state.cover_url = mb_data.get("cover_url")

        mb_tracks = mb_data.get("tracks", [])
        if mb_tracks:
            state.tracks = [
                TrackInfo(t["number"], t["title"], t["duration"])
                for t in mb_tracks
            ]
        elif toc:
            state.tracks = [TrackInfo(n, f"Track {n}", d) for n, d in toc]

        local = None
        if state.cover_url:
            local = await loop.run_in_executor(
                None, metadata.fetch_and_cache_cover, state.cover_url, disc_id
            )
            if local and state.disc_id == disc_id:
                state.cover_local_path = str(local)
        if not local and state.disc_id == disc_id:
            # The Cover Art Archive has no image for many releases it knows.
            state.cover_url = None
            await _itunes_cover(state, disc_id, loop)
    else:
        # MusicBrainz had no match — try GnuDB (CDDB) as fallback
        gnudb_data = None
        if cddb_info:
            gnudb_data = await loop.run_in_executor(
                None, metadata.lookup_disc_gnudb, cddb_info
            )
            if state.disc_id != disc_id:
                logger.info("Disc removed during metadata lookup; result discarded")
                state.loading = False
                return

        if gnudb_data:
            state.album  = gnudb_data.get("album", "Unknown Album")
            state.artist = gnudb_data.get("artist", "Unknown Artist")
            gnudb_tracks = gnudb_data.get("tracks", [])
            if gnudb_tracks:
                # GnuDB provides titles but no durations — fill from TOC.
                toc_dur = {n: d for n, d in toc}
                state.tracks = [
                    TrackInfo(t["number"], t["title"], toc_dur.get(t["number"], 0))
                    for t in gnudb_tracks
                ]
            elif toc:
                state.tracks = [TrackInfo(n, f"Track {n}", d) for n, d in toc]

            await _itunes_cover(state, disc_id, loop)
        else:
            state.album  = "Unknown Album"
            state.artist = "Unknown Artist"
            if toc:
                state.tracks = [TrackInfo(n, f"Track {n}", d) for n, d in toc]

    current = next((t for t in state.tracks if t.number == state.track_number), None)
    if current:                     # already playing: replace the generic title
        state.track_title = current.title
    state.loading = False
    logger.info(
        f"Disc loaded: '{state.album}' by '{state.artist}' "
        f"({len(state.tracks)} tracks)"
    )


# ---------------------------------------------------------------------------
# Cover art
# ---------------------------------------------------------------------------

@app.get("/cover")
def get_cover():
    state = get_state()
    if state.cover_local_path and Path(state.cover_local_path).exists():
        return FileResponse(
            state.cover_local_path,
            media_type="image/jpeg",
            headers={"Cache-Control": "max-age=3600"},
        )
    if state.cover_url:
        return JSONResponse(
            status_code=302,
            content=None,
            headers={"Location": state.cover_url},
        )
    raise HTTPException(status_code=404, detail="No cover art available")


# ---------------------------------------------------------------------------
# Device enumeration
# ---------------------------------------------------------------------------

@app.get("/devices")
def get_devices():
    with _audio_lock:
        return [dict(d) for d in _alsa_devices]


@app.post("/devices/rescan")
def rescan_devices():
    snapshot = _refresh_audio_devices("api")
    with _audio_lock:
        devices = [dict(d) for d in _alsa_devices]
    return {"ok": True, "devices": devices, "audio_state": snapshot["audio_state"]}


@app.post("/audio/device-change")
async def audio_device_change(request: Request):
    """Called by the udev audio-device-change.sh script when a sound card is
    added or removed.  Triggers an immediate refresh so the UI updates without
    manual intervention."""
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    action = body.get("action", "unknown")
    name   = body.get("name", "unknown")
    logger.info(f"[audio] udev event: action={action} name={name}")
    loop = asyncio.get_running_loop()
    snapshot = await loop.run_in_executor(None, _refresh_audio_devices, f"udev_{action}")
    if action == "add":
        async def _deferred_refresh(delay: float, reason: str):
            await asyncio.sleep(delay)
            try:
                await loop.run_in_executor(None, _refresh_audio_devices, reason)
            except Exception as e:
                logger.warning(f"[audio] deferred refresh error: {e}")

        asyncio.create_task(_deferred_refresh(0.3, "udev_add_deferred_300ms"))
        asyncio.create_task(_deferred_refresh(1.0, "udev_add_deferred_1s"))
    return {"ok": True, "audio_state": snapshot["audio_state"], "alsa_device": snapshot["alsa_device"]}


@app.get("/system/audio")
def system_audio():
    with _audio_lock:
        state = get_state()
        return {
            "devices": [{**d, "selected": d["id"] == state.alsa_device}
                        for d in _alsa_devices],
            "audio_state": state.audio_state,
            "preferred": audio_config.get_preferred(),
            "selectable": sum(bool(d.get("is_usb")) for d in _alsa_devices) > 1,
        }


@app.post("/system/audio/select")
def system_audio_select(body: dict):
    card_id = body.get("card_id")
    if not isinstance(card_id, str) or not card_id.strip():
        raise HTTPException(status_code=400, detail="Supply a USB card_id")
    _refresh_audio_devices("system_select", select_card_id=card_id)
    return system_audio()


@app.post("/system/audio/forget")
def system_audio_forget():
    _refresh_audio_devices("system_forget", forget_preferred=True)
    return system_audio()


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    return {"status": "ok", "version": __version__}


# ---------------------------------------------------------------------------
# Admin authentication
# ---------------------------------------------------------------------------
# Route-sensitivity split (docs/agent_reasoning.md D-2):
#   - Playback/status endpoints are open on the LAN.
#   - /system/* is admin-gated, except the HTML shells themselves (they must
#     load unauthenticated so the page JS can render a PIN modal).
_HTML_SHELL_PATHS = {"/system", "/system/network", "/system/roon", "/system/admin"}


def _needs_admin_auth(request: Request) -> bool:
    if auth.get_mode() == auth.MODE_OFF:
        return False
    path = request.url.path
    if not path.startswith("/system"):
        return False
    if request.method == "GET" and path in _HTML_SHELL_PATHS:
        return False
    return True


@app.middleware("http")
async def admin_gate(request: Request, call_next):
    if _needs_admin_auth(request):
        token = request.cookies.get(auth.COOKIE_NAME)
        if auth.verify_token(token) is None:
            return JSONResponse(
                {"error": "admin_auth_required"},
                status_code=401,
                headers={"WWW-Authenticate": "CDPcore-PIN"},
            )
    return await call_next(request)


@app.get("/admin_gate.js", include_in_schema=False)
def admin_gate_script():
    return FileResponse(
        Path(__file__).parent / "admin_gate.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/admin/status")
def admin_status(request: Request):
    mode = auth.get_mode()
    pin_configured = auth.is_pin_configured()
    if mode == auth.MODE_OFF:
        return {"mode": "off", "unlocked": True, "expires_at": None,
                "pin_configured": pin_configured}
    exp = auth.verify_token(request.cookies.get(auth.COOKIE_NAME))
    return {"mode": "pin", "unlocked": exp is not None, "expires_at": exp,
            "pin_configured": pin_configured}


class _UnlockRateLimit:
    """Per-IP failure tracker with progressive delay.

    Defense against PIN brute-force without account complexity. Each failed
    /admin/unlock attempt from an IP is recorded with a timestamp. The
    imposed delay grows exponentially after a threshold of consecutive
    failures, capped to a ceiling that keeps legitimate retries usable on a
    LAN appliance. A successful unlock or a quiet window of inactivity
    clears the counter for that IP.

    Tunables (chosen for an appliance on a LAN, not a public-internet API):
      BASELINE_DELAY  baseline per-attempt delay (was already 200 ms)
      THRESHOLD       failures before backoff kicks in
      MAX_BACKOFF     ceiling of the added delay (seconds)
      QUIET_RESET     entries older than this are pruned (seconds)

    Rationale for keeping this in-process and unauthenticated:
      - the appliance runs single-host; persistence across restarts is not
        required because the keyspace is small enough that the limiter only
        needs to defeat in-window brute-force, and a process restart is
        itself an admin action.
      - per-IP keying (request.client.host) is the right granularity for a
        local appliance — no account model is needed.
    """
    BASELINE_DELAY = 0.2
    THRESHOLD = 3
    MAX_BACKOFF = 30.0
    QUIET_RESET = 600  # 10 minutes

    def __init__(self) -> None:
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, ts_list: list[float], now: float) -> list[float]:
        return [t for t in ts_list if now - t < self.QUIET_RESET]

    def delay_for(self, ip: str) -> float:
        with self._lock:
            now = time.time()
            entries = self._prune(self._fails.get(ip, []), now)
            if not entries:
                self._fails.pop(ip, None)
                return self.BASELINE_DELAY
            self._fails[ip] = entries
            count = len(entries)
            if count <= self.THRESHOLD:
                return self.BASELINE_DELAY
            # 4th fail = +0.5s, 5th = +1s, 6th = +2s, 7th = +4s, ...
            extra = min(2.0 ** (count - self.THRESHOLD - 1) * 0.5, self.MAX_BACKOFF)
            return self.BASELINE_DELAY + extra

    def record_failure(self, ip: str) -> int:
        with self._lock:
            now = time.time()
            entries = self._prune(self._fails.get(ip, []), now)
            entries.append(now)
            self._fails[ip] = entries
            return len(entries)

    def record_success(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)


_unlock_limiter = _UnlockRateLimit()


@app.post("/admin/unlock")
def admin_unlock(request: Request, body: dict):
    _verify_same_origin(request)
    mode = auth.get_mode()
    if mode == auth.MODE_OFF:
        return {"ok": True, "mode": "off", "unlocked": True, "expires_at": None}

    client_ip = request.client.host if request.client else "unknown"
    time.sleep(_unlock_limiter.delay_for(client_ip))

    pin = str(body.get("pin") or "")
    if not auth.verify_pin(pin):
        fails = _unlock_limiter.record_failure(client_ip)
        if fails > _UnlockRateLimit.THRESHOLD:
            logger.warning(
                f"admin/unlock: {fails} consecutive failures from {client_ip} "
                f"(next attempt will sleep up to {_unlock_limiter.delay_for(client_ip):.1f}s)"
            )
        raise HTTPException(status_code=401, detail="invalid_pin")
    _unlock_limiter.record_success(client_ip)

    token, exp = auth.issue_token()
    resp = JSONResponse({"ok": True, "expires_at": exp})
    resp.set_cookie(
        key=auth.COOKIE_NAME,
        value=token,
        max_age=auth.SESSION_TTL,
        httponly=True,
        samesite="strict",
        path="/",
    )
    return resp


@app.post("/admin/lock")
def admin_lock():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE_NAME, path="/")
    return resp


@app.get("/admin/setup_required")
def admin_setup_required():
    """Public: whether first-boot setup (PIN choice or LAN-Trust) is still pending."""
    return {"required": auth.setup_required()}


@app.get("/setup", response_class=HTMLResponse)
def setup_page():
    return FileResponse(
        Path(__file__).parent / "welcome.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/admin/setup")
def admin_setup(request: Request, body: dict):
    """One-shot first-boot setup. 409 once an auth choice has been persisted."""
    _verify_same_origin(request)
    if not auth.setup_required():
        raise HTTPException(status_code=409, detail="already_configured")

    mode = str(body.get("mode") or "").strip().lower()
    if mode == auth.MODE_PIN:
        pin = str(body.get("pin") or "")
        try:
            auth.set_pin(pin)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        auth.set_mode(auth.MODE_PIN)
        token, exp = auth.issue_token()
        resp = JSONResponse({"ok": True, "mode": "pin", "expires_at": exp})
        resp.set_cookie(
            key=auth.COOKIE_NAME,
            value=token,
            max_age=auth.SESSION_TTL,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return resp

    if mode == auth.MODE_OFF:
        auth.set_mode(auth.MODE_OFF)
        return {"ok": True, "mode": "off"}

    raise HTTPException(status_code=400, detail="mode must be 'pin' or 'off'")


# ---------------------------------------------------------------------------
# System management
# ---------------------------------------------------------------------------

@app.get("/system", response_class=HTMLResponse)
def system_page():
    return FileResponse(
        Path(__file__).parent / "system.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/system/info")
def system_info_endpoint():
    return {**system_info.get_system_info(), "power": power.snapshot()}


@app.get("/system/playback/config")
def system_playback_config():
    return {**playback_config.get_persisted(),
            "effective_read_mode": playback_config.get_settings()["read_mode"]}


@app.post("/system/playback/config")
def system_playback_save(body: dict):
    settings = playback_config.save_settings(body)
    return {"ok": True, **settings,
            "effective_read_mode": playback_config.get_settings()["read_mode"]}


@app.get("/system/playback/status")
def system_playback_status():
    state = get_state()
    _sync_player_status(state)
    return {"read_errors": state.read_errors, "c2_frames": state.c2_frames,
            "c2_available": state.c2_available, "read_mode": state.read_mode}


@app.post("/system/admin/set_pin")
def system_admin_set_pin(body: dict):
    """Change the admin PIN. Requires an already-unlocked session
    (enforced by the admin_gate middleware on /system/*)."""
    new_pin = str(body.get("new_pin") or "")
    try:
        auth.set_pin(new_pin)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@app.post("/system/admin/set_mode")
def system_admin_set_mode(body: dict):
    """Toggle the admin-auth mode. Session-gated by admin_gate middleware.

    off -> pin: if no PIN exists yet (user came from first-boot LAN-Trust),
    a `new_pin` must be supplied and is set atomically with the mode flip.
    If a PIN already exists, a new one is optional (replaces).

    pin -> off: requires re-entering the current PIN as a guard against an
    unattended-browser takeover. Only enforced when a PIN is configured —
    if there is none, there is nothing to take over.
    """
    mode = str(body.get("mode") or "").strip().lower()
    if mode not in (auth.MODE_PIN, auth.MODE_OFF):
        raise HTTPException(status_code=400, detail="mode must be 'pin' or 'off'")

    if mode == auth.MODE_PIN:
        new_pin = str(body.get("new_pin") or "")
        if new_pin:
            try:
                auth.set_pin(new_pin)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
        elif not auth.is_pin_configured():
            raise HTTPException(status_code=400, detail="pin_required")

    elif mode == auth.MODE_OFF and auth.is_pin_configured():
        time.sleep(0.2)
        pin = str(body.get("pin") or "")
        if not auth.verify_pin(pin):
            # 403 (not 401) so admin_gate.js doesn't treat this as an expired
            # session and pop its unlock modal — this is a failed re-auth
            # challenge on an otherwise valid session, which the caller
            # surfaces inline in the auth card.
            raise HTTPException(status_code=403, detail="invalid_pin")

    auth.set_mode(mode)
    return {"ok": True, "mode": mode}


_SYSTEM_ACTIONS = {
    "restart_backend":        ["sudo", "systemctl", "restart", "cdpcore-backend"],
    "restart_extension":      ["sudo", "systemctl", "restart", "cdpcore-extension"],
    "reboot":                 ["sudo", "systemctl", "reboot"],
    "poweroff":               ["sudo", "systemctl", "poweroff"],
    "roon_bridge_start":      ["sudo", "systemctl", "start",   "roonbridge"],
    "roon_bridge_stop":       ["sudo", "systemctl", "stop",    "roonbridge"],
    "roon_bridge_restart":    ["sudo", "systemctl", "restart", "roonbridge"],
    "roon_bridge_enable":     ["sudo", "systemctl", "enable",  "roonbridge"],
    "roon_bridge_disable":    ["sudo", "systemctl", "disable", "roonbridge"],
}


def _run_deferred(cmd: list, delay: float = 0.6):
    """Run a shell command after a short delay (lets the HTTP response be sent first)."""
    def _go():
        time.sleep(delay)
        subprocess.run(cmd)
    threading.Thread(target=_go, daemon=True).start()


def _normalize_version(v: str) -> str:
    return str(v or "").strip().lstrip("v")


def _version_key(v: str) -> tuple:
    core = _normalize_version(v).split("-", 1)[0]
    parts = []
    for item in core.split("."):
        try:
            parts.append(int(item))
        except ValueError:
            parts.append(0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def _update_available(current: str, latest: str) -> bool:
    return _version_key(latest) > _version_key(current)


def _latest_release() -> dict:
    try:
        with httpx.Client(timeout=6.0, headers={"User-Agent": "CDPcore"}) as client:
            response = client.get(_LATEST_RELEASE_URL)
            response.raise_for_status()
            data = response.json()
    except Exception as e:
        logger.warning(f"update check failed: {e}")
        return {
            "current": __version__,
            "latest": None,
            "update_available": False,
            "notes_url": None,
            "published_at": None,
            "reachable": False,
        }

    tag = str(data.get("tag_name") or "").strip()
    return {
        "current": __version__,
        "latest": tag,
        "update_available": bool(tag) and _update_available(__version__, tag),
        "notes_url": data.get("html_url"),
        "published_at": data.get("published_at"),
        "reachable": True,
    }


def _read_update_status() -> dict:
    try:
        data = json.loads(_UPDATE_STATUS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"phase": "unknown"}
        data.setdefault("phase", "unknown")
        return data
    except FileNotFoundError:
        return {"phase": "idle"}
    except Exception as e:
        return {"phase": "unknown", "error": str(e)}


def _write_update_json(path: Path, data: dict) -> None:
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8")
    tmp.replace(path)


@app.get("/system/update/check")
def system_update_check():
    return _latest_release()


@app.get("/system/update/status")
def system_update_status():
    return _read_update_status()


@app.post("/system/update/apply")
def system_update_apply():
    release = _latest_release()
    if not release.get("reachable"):
        raise HTTPException(status_code=503, detail="update_check_unreachable")
    if not release.get("update_available"):
        raise HTTPException(status_code=409, detail="no_update_available")

    tag = release.get("latest")
    _write_update_json(_UPDATE_REQUEST_FILE, {"tag": tag})
    _write_update_json(_UPDATE_STATUS_FILE, {"phase": "requested", "version": tag})
    _run_deferred(["sudo", "systemctl", "start", "cdpcore-update"])
    return {"ok": True, "started": True, "tag": tag}


@app.post("/system/action")
def system_action(body: dict):
    action = body.get("action", "")

    if action == "restart_all":
        # Extension first (sync), then backend (deferred — kills this process)
        subprocess.run(["sudo", "systemctl", "restart", "cdpcore-extension"])
        _run_deferred(["sudo", "systemctl", "restart", "cdpcore-backend"])
        return {"ok": True}

    if action in _SYSTEM_ACTIONS:
        cmd = _SYSTEM_ACTIONS[action]
        # Anything that may kill this process runs deferred
        _run_deferred(cmd)
        return {"ok": True}

    raise HTTPException(status_code=400, detail=f"Unknown action: {action}")


@app.get("/system/network", response_class=HTMLResponse)
def network_config_page():
    return FileResponse(
        Path(__file__).parent / "network_config.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/system/network/info")
async def system_network_info():
    """Return current network configuration (hostname, ethernet, wifi)."""
    loop = asyncio.get_running_loop()
    hostname  = socket.gethostname()
    ethernet  = await loop.run_in_executor(None, net_mgr.get_ethernet_connections)
    radio     = await loop.run_in_executor(None, net_mgr.wifi_radio_state)
    wifi_conn = await loop.run_in_executor(None, net_mgr.get_current_wifi_connection)
    wifi_ip   = await loop.run_in_executor(None, net_mgr.get_wifi_current_ip)
    networks  = await loop.run_in_executor(None, net_mgr.wifi_list)
    return {
        "hostname": hostname,
        "ethernet": ethernet,
        "wifi": {
            "radio":        radio,
            "connected_to": wifi_conn,
            "current_ip":   wifi_ip,
            "networks":     networks,
        },
    }


@app.post("/system/network/hostname")
async def system_set_hostname(body: dict):
    name = (body.get("hostname") or "").strip()
    if not name or not all(c.isalnum() or c in "-" for c in name):
        raise HTTPException(status_code=400, detail="Invalid hostname")
    loop = asyncio.get_running_loop()
    ok, err = await loop.run_in_executor(None, net_mgr.set_hostname, name)
    if not ok:
        return {"ok": False, "error": err}
    return {"ok": True}


@app.post("/system/network/ethernet")
async def system_set_ethernet(body: dict):
    connection = body.get("connection", "")
    method     = body.get("method", "dhcp")
    loop = asyncio.get_running_loop()
    if method == "dhcp":
        ok, err = await loop.run_in_executor(None, net_mgr.set_ethernet_dhcp, connection)
    elif method == "static":
        address = (body.get("address") or "").strip()
        gateway = (body.get("gateway") or "").strip()
        dns     = (body.get("dns") or "").strip()
        if not address:
            raise HTTPException(status_code=400, detail="address required for static")
        ok, err = await loop.run_in_executor(
            None, net_mgr.set_ethernet_static, connection, address, gateway, dns
        )
    else:
        raise HTTPException(status_code=400, detail=f"Unknown method: {method}")
    if not ok:
        return {"ok": False, "error": err}
    return {"ok": True}


@app.post("/system/network/wifi/radio")
async def system_wifi_radio(body: dict):
    on = bool(body.get("on", True))
    loop = asyncio.get_running_loop()
    ok, err = await loop.run_in_executor(None, net_mgr.wifi_set_radio, on)
    if not ok:
        return {"ok": False, "error": err}
    return {"ok": True}


@app.post("/system/network/wifi/scan")
async def system_wifi_scan():
    loop = asyncio.get_running_loop()
    networks = await loop.run_in_executor(None, net_mgr.wifi_scan)
    return {"ok": True, "networks": networks}


@app.post("/system/network/wifi/connect")
async def system_wifi_connect(body: dict):
    ssid     = (body.get("ssid") or "").strip()
    password = body.get("password") or ""
    hidden   = bool(body.get("hidden", False))
    if not ssid:
        raise HTTPException(status_code=400, detail="ssid required")
    loop = asyncio.get_running_loop()
    ok, err = await loop.run_in_executor(None, net_mgr.wifi_connect, ssid, password, hidden)
    if not ok:
        return {"ok": False, "error": err}
    return {"ok": True}


@app.post("/system/network/wifi/disconnect")
async def system_wifi_disconnect(body: dict):
    connection = (body.get("connection") or "").strip()
    if not connection:
        raise HTTPException(status_code=400, detail="connection required")
    loop = asyncio.get_running_loop()
    ok, err = await loop.run_in_executor(None, net_mgr.wifi_disconnect, connection)
    if not ok:
        return {"ok": False, "error": err}
    return {"ok": True}


_EXTENSION_SETTINGS = Path("/home/cdplayer/.config/cdpcore-extension/settings.json")
_EXTENSION_STATE     = Path("/var/cache/cd-player/roon-state.json")


@app.get("/system/roon", response_class=HTMLResponse)
def roon_config_page():
    return FileResponse(
        Path(__file__).parent / "roon_config.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/system/admin", response_class=HTMLResponse)
def admin_config_page():
    return FileResponse(
        Path(__file__).parent / "admin_config.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/system/roon/info")
def system_roon_info():
    rb  = system_info.get_roon_bridge_info()   # None if not installed
    ext = system_info.get_service_status("cdpcore-extension")

    # State written by the extension on pair/unpair
    roon_state: dict = {}
    try:
        roon_state = json.loads(_EXTENSION_STATE.read_text())
    except Exception:
        pass

    # Extension settings managed from this page
    settings: dict = {}
    try:
        settings = json.loads(_EXTENSION_SETTINGS.read_text())
    except Exception:
        pass

    return {
        "roon_bridge": rb,
        "extension": {
            **ext,
            "paired":     roon_state.get("paired", False),
            "core_name":  roon_state.get("core_name"),
            "updated_at": roon_state.get("updated_at"),
        },
        "settings": settings,
    }


@app.post("/system/roon/settings")
def system_roon_save_settings(body: dict):
    """Persist a subset of extension settings; extension reloads via fs.watchFile."""
    allowed = {"zone_name"}
    try:
        current: dict = {}
        try:
            current = json.loads(_EXTENSION_SETTINGS.read_text())
        except Exception:
            pass
        for k in allowed:
            if k in body:
                current[k] = body[k]
        _EXTENSION_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        _EXTENSION_SETTINGS.write_text(json.dumps(current, indent=2))
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/system/logs")
def system_logs(n: int = 150):
    """Return the last N lines of the backend service journal."""
    try:
        result = subprocess.run(
            ["journalctl", "-u", "cdpcore-backend", "-n", str(n), "--no-pager", "--output=short"],
            capture_output=True,
            timeout=5,
        )
        lines = result.stdout.decode("utf-8", errors="replace").splitlines()
        return {"lines": lines}
    except Exception as e:
        return {"lines": [f"Error retrieving logs: {e}"]}
