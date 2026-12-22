"""Power health, observed from the side.

A Raspberry Pi reports when its 5 V supply drops. This module samples that one
flag once a second from its own thread and counts what happened. It only reads
a kernel file: it sends nothing to the drive, the DAC or the player, takes none
of their locks and changes none of their state. Without the sensor (another
board, a container) everything reports "not available".

The drive, the hub and the DAC have no sensor. For them only the incidents the
player itself saw while a disc was playing are counted, reported through note()
by the code that saw them: the drive stalled, the drive was lost, the DAC was
lost. They can have other causes than power (a damaged disc, a loose cable).
Unplugging the drive or switching the DAC off while nothing plays is not one.
"""
import glob
import logging
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)

SENSOR_NAME = "rpi_volt"
SAMPLE_SECONDS = 1.0
ACTIVE_STATES = ("playing", "paused")
NOTED = ("drive_stalls", "drive_lost", "dac_lost")     # playback incidents


def find_sensor() -> Optional[str]:
    """Path of the low-voltage alarm of the Raspberry Pi, or None."""
    for name_file in sorted(glob.glob("/sys/class/hwmon/hwmon*/name")):
        try:
            with open(name_file) as f:
                if f.read().strip() == SENSOR_NAME:
                    return name_file[:-len("name")] + "in0_lcrit_alarm"
        except OSError:
            continue
    return None


def read_sensor(path: Optional[str]) -> Optional[bool]:
    """True while the supply is low, False while it is fine, None if unknown."""
    if not path:
        return None
    try:
        with open(path) as f:
            return f.read().strip() == "1"
    except (OSError, ValueError):
        return None


class PowerMonitor:
    def __init__(self):
        self._lock = threading.Lock()
        self._low: Optional[bool] = None
        self._events = 0
        self._during_playback = 0
        self._last_event: Optional[float] = None
        self._playback_warning = False
        self._state = "idle"
        self._noted = dict.fromkeys(NOTED, 0)

    def tick(self, low: Optional[bool], state: str, now: Optional[float] = None) -> None:
        """One sample: the sensor reading and the player state at that moment."""
        with self._lock:
            if state == "playing" and self._state not in ACTIVE_STATES:
                self._playback_warning = False          # a new Play starts clean
            active = state in ACTIVE_STATES
            if low and not self._low:
                self._events += 1
                self._last_event = time.time() if now is None else now
                if active:
                    self._during_playback += 1
                logger.warning("Power: low voltage on the Raspberry Pi supply (%s, event %s)",
                               "during playback" if active else "player idle", self._events)
            if low and active:
                self._playback_warning = True
            self._low, self._state = low, state

    def note(self, kind: str) -> None:
        """Count a playback incident the player saw: one of NOTED."""
        with self._lock:
            if kind in self._noted:
                self._noted[kind] += 1

    def playback_warning(self) -> bool:
        """The supply dropped during the playback that is running now."""
        with self._lock:
            return self._playback_warning and self._state in ACTIVE_STATES

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "available": self._low is not None,
                "low_now": bool(self._low),
                "events": self._events,
                "during_playback": self._during_playback,
                "last_event": self._last_event,
                **self._noted,
            }


_monitor = PowerMonitor()
_thread: Optional[threading.Thread] = None


def _run(get_state: Callable[[], str]) -> None:
    sensor = find_sensor()
    logger.info("Power: %s", f"watching {sensor}" if sensor else "no supply sensor on this board")
    while True:
        try:
            _monitor.tick(read_sensor(sensor), get_state())
        except Exception:                               # never let this thread matter
            logger.debug("Power: sample failed", exc_info=True)
        time.sleep(SAMPLE_SECONDS)


def start(get_state: Callable[[], str]) -> None:
    """Start sampling. get_state returns the player state as a plain string."""
    global _thread
    if _thread is None:
        _thread = threading.Thread(target=_run, args=(get_state,), daemon=True, name="power")
        _thread.start()


def note(kind: str) -> None:
    _monitor.note(kind)


def playback_warning() -> bool:
    return _monitor.playback_warning()


def snapshot() -> dict:
    return _monitor.snapshot()
