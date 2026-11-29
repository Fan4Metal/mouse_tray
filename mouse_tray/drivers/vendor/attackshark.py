"""Attack Shark wireless mice (Beken / Feeling Technology dongle).

Unlike every request/reply vendor in this package, these dongles *push*
unsolicited status reports on a vendor HID collection every 2-4 seconds -- no
command is ever sent. So this driver does not :meth:`_transact`; it opens the
collection and waits for the next pushed input report. The reports ride the
vendor-defined interface (interface 2), tagged with the oddly-numbered usage
page ``0x000A``; that page is unique among the device's collections, so it pins
the right one.

Report layout
=============

The 5-byte report (numbered ID ``0x03``) is one instance of a small generic
event format the dongle uses for *every* asynchronous message::

    03 DD EE P1 P2
    |  |  |  |  |
    |  |  |  |  `-- param 2
    |  |  |  `----- param 1
    |  |  `-------- event code
    |  `----------- device id
    `-------------- event opcode, always 0x03

Event code ``0x40`` (``0x41`` is also seen in the wild) is the battery event.
The vendor software calls it the *device connection message*, but battery state
is what it actually carries: ``P1`` is the charging state (``1`` normal /
discharging, ``2`` fully charged, ``3`` charging in progress -- also indicating
wired/docked charging) and ``P2`` is the charge level.

The device id is not a constant -- it names the model, not the vendor, and the
``1D57:FA60`` dongle is shared across much of the line, so it is the only
in-band model marker. Confirmed/published ids: G3 Pro ``0x0E`` (wireless
``1D57:FA60`` verified pushing every 4.0 s while discharging and every 2.0 s
while charging; wired ``1D57:212C`` verified pushing every 2.0 s with ``P1=3``
and real percent), X3 ``0x4D`` (wired ``0xFA61``), X11 ``0x55``, R1 ``0x10``,
X6 ``0x85``, X11 Pro ``0xBE``, X11 SE ``0x07``. The driver uses the device id
to resolve the model name at runtime.

Level encoding:

* On G3 Pro (``0x0E``), X11 (``0x55``) and newer models, ``P2`` is a plain
  ``0..100`` percent (e.g. ``0x51`` = 81%, ``0x60`` = 96%).
* Earlier R1 / X3 units reporting device id ``0x10`` encode ``P2`` in steps of
  ten (``0x07`` -> 70%, ``0x0a`` -> 100%) and keep ``P1 = 0x01`` while charging;
  only ``0x10`` uses that decile scaling (strictly ``0..10``).

Note also that opcode ``0x03`` is shared by *every* asynchronous event the
dongle sends (DPI changes ``0x10``, profile switches ``0x80``, command ACKs
``0x50``), so the reader filters on both report id ``0x03`` and event code
``0x40``/``0x41``.

One more quirk worth knowing when a reading looks too good: on the X11 the
first battery report after the link comes up can read ``0x64`` (100%) before
the firmware has measured anything, with the true value arriving in a later
report.

Wired mode
==========

On the cable the mouse enumerates under its own wired PID (e.g. ``0xFA61`` for
X3, ``0x212C`` for G3 Pro). Models like the G3 Pro (``0x212C``) expose the
same ``0x000A`` collection and push live ``0x03`` battery reports every ~2 s,
so wired mode tries reading the battery collection first. If an older wired
model stays silent on ``0x000A``, the driver caches that PID as silent and
falls back to reporting charging without a level.

Originally reverse-engineered from a USB capture of the Attack Shark X3 and
verified live against an Attack Shark G3 Pro (2.4G discharging, 2.4G charging,
and direct USB-C cable). The event format, device-id table, charging-state
field and first-report quirk come from HarukaYamamoto0's notes on the X11,
contributed in https://github.com/Fan4Metal/mouse_tray/issues/1 and documented
at https://github.com/HarukaYamamoto0/attack-shark-x11-driver/tree/main/docs/messages
"""

from __future__ import annotations

import logging
import time
from contextlib import suppress
from typing import ClassVar

import hid  # hidapi -- the single core transport dependency

from ...battery import BatteryStatus
from ..bus import matching
from ..driver import MouseModel, register
from ..hid import HidDriver

log = logging.getLogger(__name__)

_VID = 0x1D57
_PID_WIRELESS = 0xFA60

_BATTERY_REPORT_ID = 0x03  # event opcode, shared by every pushed event
_BATTERY_EVENTS = frozenset({0x40, 0x41})
_REPORT_LEN = 8  # report is 5 bytes; read a little extra to be safe
_DEVICE_ID_BYTE = 1
_EVENT_BYTE = 2
_STATE_BYTE = 3  # param 1: charging state
_LEVEL_BYTE = 4  # param 2: battery level
_STATE_NORMAL = 0x01
_STATE_FULL = 0x02
_STATE_CHARGING = 0x03
_VALID_STATES = frozenset({_STATE_NORMAL, _STATE_FULL, _STATE_CHARGING})

# Legacy 0x10 firmware (R1 / early X3 captures) reports 0..10 deciles and
# keeps P1=0x01 while charging.
_DECILE_DEVICE_IDS = frozenset({0x10})
_DEVICE_NAMES: dict[int, str] = {
    0x0E: "Attack Shark G3 Pro",
    0x10: "Attack Shark X3",
    0x4D: "Attack Shark X3",
    0x55: "Attack Shark X11",
    0x85: "Attack Shark X6",
    0xBE: "Attack Shark X11 Pro",
    0x07: "Attack Shark X11 SE",
}

#: G3 Pro pushes every ~4 s discharging and every ~2 s charging/wired.
_WIRELESS_TIMEOUT_MS = 5000
_WIRED_TIMEOUT_MS = 3000

# The battery report lives on this collection (see module docstring).
_USAGE_PAGE = 0x000A
_USAGE = 0x0000
_INTERFACE = 2

_RECEIVER_MODEL = MouseModel(
    "Attack Shark 2.4G",
    _VID,
    _PID_WIRELESS,
    None,
    _USAGE_PAGE,
    _USAGE,
    _INTERFACE,
)


def _parse_battery(report: list[int]) -> tuple[int, BatteryStatus] | None:
    """Decode one ``0x03`` battery event into ``(device_id, BatteryStatus)``."""
    if len(report) <= _LEVEL_BYTE or report[0] != _BATTERY_REPORT_ID:
        return None
    if report[_EVENT_BYTE] not in _BATTERY_EVENTS:
        return None

    device_id = report[_DEVICE_ID_BYTE]
    state = report[_STATE_BYTE]
    raw = report[_LEVEL_BYTE]

    if state not in _VALID_STATES:
        log.warning("Attack Shark unexpected state 0x%02X (id=0x%02X, raw=%s)", state, device_id, raw)
        return None

    decile = device_id in _DECILE_DEVICE_IDS
    max_raw = 10 if decile else 100
    if not 0 <= raw <= max_raw:
        log.warning("Attack Shark implausible battery byte %s (id=0x%02X)", raw, device_id)
        return None
    percent = raw * 10 if decile else raw

    charging = state == _STATE_CHARGING and percent < 100
    full = (
        state == _STATE_FULL
        or (state == _STATE_CHARGING and percent >= 100)
        or (decile and percent >= 100)
    )
    return device_id, BatteryStatus(
        present=True,
        percent=percent,
        charging=charging,
        full=full,
        asleep=False,
    )


@register
class AttackSharkDriver(HidDriver):
    vendor = "Attack Shark"
    note = (
        "Attack Shark models share the 1D57:FA60 receiver; "
        "the model name is identified from the first battery report."
    )
    models: ClassVar[list[MouseModel]] = [
        MouseModel("Attack Shark X3", _VID, _PID_WIRELESS, 0xFA61, _USAGE_PAGE, _USAGE, _INTERFACE),
        MouseModel("Attack Shark G3 Pro", _VID, _PID_WIRELESS, 0x212C, _USAGE_PAGE, _USAGE, _INTERFACE),
    ]

    def __init__(self, model: MouseModel):
        super().__init__(model)
        self._name: str | None = None
        self._silent_wired_pid: int | None = None

    @property
    def name(self) -> str:
        return self._name or self.model.name

    @classmethod
    def _wired_model(cls) -> MouseModel | None:
        return next((m for m in cls.models if matching(_VID, m.pid_wired)), None)

    @classmethod
    def detect_all(cls) -> list[AttackSharkDriver]:
        if matching(_VID, _PID_WIRELESS):
            return [cls(_RECEIVER_MODEL)]
        wired = cls._wired_model()
        return [cls(wired)] if wired is not None else []

    @staticmethod
    def _path_for(pid: int) -> bytes | None:
        """Resolve the ``0x000A`` battery collection path for a specific PID."""
        for device in matching(_VID, pid):
            if (
                device["usage_page"] == _USAGE_PAGE
                and device["usage"] == _USAGE
                and device["interface_number"] == _INTERFACE
            ):
                return device["path"]
        return None

    def read_status(self) -> BatteryStatus:
        wired = self._wired_model()
        if wired is not None:
            return self._read_wired(wired)
        self._silent_wired_pid = None
        return self._read_wireless()

    def _read_wired(self, wired: MouseModel) -> BatteryStatus:
        self._name = wired.name
        if wired.pid_wired is not None and wired.pid_wired != self._silent_wired_pid:
            path = self._path_for(wired.pid_wired)
            if path is not None:
                parsed, timed_out = self._read_battery(path, _WIRED_TIMEOUT_MS)
                if parsed is not None:
                    device_id, status = parsed
                    self._name = _DEVICE_NAMES.get(device_id, wired.name)
                    log.info(
                        "%s battery=%s%% charging=%s full=%s (wired)",
                        self.name,
                        status.percent,
                        status.charging,
                        status.full,
                    )
                    return status
                if timed_out:
                    self._silent_wired_pid = wired.pid_wired

        # Fallback for wired units that stay silent on 0x000A: report charging only.
        log.info("%s wired: charging, level not reported", self.name)
        return BatteryStatus(present=True, percent=None, charging=True)

    def _read_wireless(self) -> BatteryStatus:
        path = self._path_for(_PID_WIRELESS)
        if path is None:
            return BatteryStatus.absent()

        parsed, _ = self._read_battery(path, _WIRELESS_TIMEOUT_MS)
        if parsed is None:
            return BatteryStatus.absent()

        device_id, status = parsed
        self._name = _DEVICE_NAMES.get(device_id, _RECEIVER_MODEL.name)
        log.info(
            "%s battery=%s%% charging=%s full=%s",
            self.name,
            status.percent,
            status.charging,
            status.full,
        )
        return status

    def _read_battery(self, path: bytes, timeout_ms: int) -> tuple[tuple[int, BatteryStatus] | None, bool]:
        """Wait for the next pushed battery report on ``path``.

        Returns ``(parsed, timed_out)``. ``parsed`` is ``None`` on open/read
        failure or timeout; ``timed_out`` is ``True`` only when the timeout
        elapsed without a valid battery report.
        """
        device = hid.device()
        try:
            device.open_path(path)
        except OSError as exc:
            log.warning("%s could not open battery collection: %s", self.name, exc)
            return None, False
        try:
            deadline = time.monotonic() + timeout_ms / 1000
            while True:
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    log.info("%s no battery push within %.1fs", self.name, timeout_ms / 1000)
                    return None, True
                data = device.read(_REPORT_LEN, timeout_ms=remaining_ms)
                if not data:
                    continue
                log.debug("%s event report: %s", self.name, data)
                if parsed := _parse_battery(data):
                    return parsed, False
                # Non-battery 0x03 event or invalid payload -> keep waiting until deadline.
        except OSError as exc:
            log.warning("%s HID read failed: %s", self.name, exc)
            return None, False
        finally:
            with suppress(Exception):
                device.close()
