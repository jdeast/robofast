"""Alpaca Dome server for an Aqawan two-shutter roll-off enclosure.

One Alpaca **Dome** (device 0) stands for the whole Aqawan, whose PAC
controller it drives through :class:`~robofast.devices.aqawan_pac.PACClient`.

Members
-------
* ``OpenShutter`` opens both shutters in the configured order, the legacy
  way (``minerva_library/aqawan.py`` in MinervaCollaboration/minerva-control,
  ``open_both``/``open_shutter``, lines 188-256): lights off, then for each
  shutter in ``open_order`` -- unless it is already ``OPEN`` -- send
  ``OPEN_SHUTTER_n``, require ``Success=TRUE``, and wait (polling ``STATUS``)
  while it reports ``OPENING``, up to ``shutter_open_timeout``; it must end
  ``OPEN`` before the next one is commanded. Any failure stops the sequence
  (the second shutter is never opened after the first failed), except a
  lone PAC timeout on a background ``OPEN_SHUTTER_n`` (no reply in time:
  the PAC may well have taken it): ``STATUS`` is read again (for up to
  ``start_grace``), a shutter that started moving is waited for as usual,
  and one that did not is sent ``OPEN_SHUTTER_n`` again, at most
  ``open_command_retries`` times (n20261215: one 4 s timeout on Aqawan 1's
  second shutter read ``shutterError``, and the supervisor kept the roof
  shut for its 30 min backoff). A shutter that faults, stops or stays put
  is still a failure at once. Legacy MINERVA
  used order ``[2, 1]`` for aqawan1 ("reverse", ``domeControl.py:67``) and
  ``[1, 2]`` for aqawan2. The interlock checks and the *first* open command
  run inside the call, so a PAC refusal (``Heartbeat timer expired``, ``Estop
  active``, ...) is returned to the caller; lights-off (after that first
  command, unlike legacy, so the call returns quickly) and the rest run in
  the background. ``Slewing`` is true while either shutter moves (IDomeV3).
* ``CloseShutter`` cancels any open sequence, then sends ``close_command``
  (default ``CLOSE_SEQUENTIAL``, the legacy close, ``aqawan.py:281``). Close
  and ``STOP`` pre-empt any routine PAC exchange in flight. The call is
  answered within ``request_timeout - 0.5`` s: a close whose PAC exchange
  is still running then carries on in the background (ASCOM CloseShutter
  is asynchronous) and reads ``shutterClosing``; if it fails later, an
  enclosure not closed reads ``shutterError``.
* ``ShutterStatus`` is the shutters' *position*; a fault is a separate axis
  (JDE, 2026-10-31: "closed and fault" is two states, and the dangerous one
  is "open and fault"). ``closed`` only if both report ``CLOSED``, fault or
  not; ``closing`` if either is closing; ``shutterError`` for a PAC
  ``Fault``/``Error`` with a shutter open or part-way open, a failed open
  sequence, an unexpected state string, or one open and one closed with no
  sequence running; ``open`` if both are open; else ``opening``. (Closing
  wins over Fault/Error: the enclosure is getting safe, and the supervisor
  re-commands a close that takes longer than its ``shutter_timeout``.) So
  "open and fault" reads ``shutterError`` and the supervisor closes, while
  "closed and fault" reads ``closed`` and nothing is re-sent. When the
  Fault/Error flags appear, the PAC's ``GET_FAULTS``/``GET_ERRORS`` text is
  logged. A shutter string the server does not know (the PAC's state after
  ``STOP`` or an E-stop mid-travel is not yet known) is ``shutterError``,
  and the raw string is logged once.
* ``AbortSlew`` cancels the open sequence, sends ``STOP``, then re-reads
  ``STATUS`` and logs the shutter strings the PAC reports.
* ``Action("Heartbeat", "")`` sends ``HEARTBEAT`` (the contract is in
  :mod:`robofast.heartbeat_watchdog`; the PAC itself closes the
  shutters when the pings stop, and refuses to open until they resume; its
  timeout is 60 s, confirmed by JDE 2026-10-31).
  ``Action("Status", "")`` returns the parsed PAC status as JSON;
  ``GetFaults``/``GetErrors`` return the PAC's text.
* ``Action("Faults", "")`` is the fault channel (read-only): JSON
  ``{"fault": bool, "error": bool, "faults": str|null, "errors": str|null,
  "estop": bool, "shutters": [s1, s2]}``, from a STATUS at most
  ``status_max_age`` old (``faults``/``errors`` are the PAC's text, once
  fetched; ``estop`` is true when that text names an emergency stop). The
  safety supervisor polls it (``SafetyConfig.fault_action``) and alarms.
  With ``noncritical_errors`` configured it also carries
  ``"errors_noncritical": bool`` and ``"error_names": [...]`` (below).
  ``"pac"`` carries the same STATUS's readings for telemetry
  (:func:`pac_values`: temperatures, humidity, doors, the Fault/Error
  flags, the operating mode, the lights, and the reading's ``age`` in s):
  the supervisor passes them on in its ``GET /status``, so the PAC is not
  asked again for them.
* ``Action("ClearFaults", note)`` sends ``CLEAR_FAULTS`` then
  ``CLEAR_ERRORS``, logged with ``note`` (who and why). It is refused unless
  both shutters are reported ``CLOSED`` and no open sequence runs. It is for
  an operator, through the supervisor (``POST /faults/clear``); the dome
  owner makes it privileged (``"Action:ClearFaults"`` in
  :data:`robofast.safety.ENCLOSURE_MEMBERS`), so a sequencer cannot
  call it. The supervisor's automatic clear (``fault_auto_clear``, JDE
  2026-10-31; policy in :mod:`robofast.safety`) sends a note starting
  with ``auto:``; such a clear is also refused here while the PAC's text
  names an E-stop or an emergency close is latched (only an operator
  releases either).
* The routine ``CLEAR_FAULTS`` (below) runs in the server's own loop.
* ``OpenShutter`` is refused (``InvalidOperationException``) while the PAC
  reports a Fault or a critical Error (below), or an operating mode other than ``AUTO``, and
  (only if ``interlock_doors`` names them) a door that is not ``CLOSED``.
  Door state does not matter for observing (JDE, 2026-10-31), so the default
  interlocks no doors.
* ``PUT /robofast/v1/emergency_close`` (not Alpaca; only with an
  ``emergency_close`` config entry) is the observer console's close-only
  channel for when the safety supervisor does not answer
  (:mod:`robofast.emergency`): a bearer token whose SHA-256 is in the
  config, then ``CloseShutter`` and nothing else. It does not wait for the
  telescopes to park. The close is latched: ``Faults`` reports it (so the
  supervisor alarms and will not open) and ``OpenShutter`` is refused until
  ``ClearFaults``; each close and clear is logged to ``emergency_close.log``.
* No azimuth, altitude, park, home or slaving: those members raise
  ``NotImplementedException``; the ``Can*`` flags say so.
* ``"read_only": true`` makes a **shadow** server for a PAC that another
  controller owns (MINERVA's legacy dome daemon): it sends only ``STATUS``,
  ``GET_FAULTS`` and ``GET_ERRORS`` (the PAC client refuses anything else
  before it reaches the wire), and ``OpenShutter``, ``CloseShutter``,
  ``AbortSlew``, ``Action("Heartbeat")`` and ``Action("ClearFaults")``
  answer ``InvalidOperationException``. It **cannot close the enclosure**:
  never point a safety supervisor at it. ``emergency_close`` is refused in
  the same config. Use a long ``status_max_age`` so the PAC sees few extra
  ``STATUS`` requests.

Routine fault clearing
----------------------
Legacy MINERVA's dome daemon (``minerva_library/domeControl.py``, lines
85-100) sent ``CLEAR_FAULTS`` to each Aqawan's PAC on every pass of its 14 s
loop, and mailed once when the reply named an ``Estop`` (and again when it no
longer did). On 2026-12-05 an E-stop latched in MINERVA Aqawan 1's PAC; the
E-stop was reset at the enclosure on 12-07, but the PAC kept the latched
``Estop`` fault until a hand-sent ``CLEAR_FAULTS`` on 12-08 (it cleared at
once, for good). JDE 2026-12-08: match legacy. So the server sends
``CLEAR_FAULTS`` every ``clear_faults_interval`` (14 s; null: off), whatever
the shutters, an open sequence or the supervisor's mode, and never from a
``read_only`` server: it moves nothing. It lives here, not in the
supervisor, because like legacy's daemon it must run whatever the
supervisor's mode or policy, or whether it runs at all, and because only
the server sees the PAC's reply. Never ``CLEAR_ERRORS``, ``RESET_PAC``, the
emergency close latch, or anything that moves. :meth:`Aqawan.routine_clear`
says how it judges the result: a fault that is gone afterwards was a stale
latch (logged once per clear, counted in the fault channel's
``routine_clear``); one still present afterwards *persists* (an E-stop
still pressed): logged once per change, reported on the fault channel
(``estop`` for an E-stop) until a later routine clear leaves no fault, and
``OpenShutter`` is refused meanwhile. ``docs/aqawan.md`` has the details.

Non-critical errors
-------------------
Some PAC errors are sensors that have been broken for years and cannot be
cleared (MINERVA Aqawan 2, 2026-12-07: ``SmokeAlarmPower``,
``PanelFansUnderSpd``, ``DUPS_TVS``; ``CLEAR_ERRORS`` answers ``errors
still present``). ``noncritical_errors`` lists such names. While the PAC
reports Error and its ``GET_ERRORS`` text (:func:`parse_error_names`)
names only listed errors, the Error is *non-critical*: ``OpenShutter`` is
allowed, an open enclosure reads ``open`` (not ``shutterError``), the
open sequence carries on, and the fault channel says
``"errors_noncritical": true`` (the safety supervisor then does not count
the Error as a fault; :mod:`robofast.safety`). Each change of the names or
of the verdict is logged once. Everything else stays critical, exactly as
without the key: the text missing (not yet read, or the read failed), older
than ``errors_max_age`` (it is re-read every ``errors_refresh`` while the
Error lasts, and freshly before an open), unparseable, or naming any error
not listed -- so a new error appearing while open makes it
``shutterError`` within about ``errors_refresh``. A Fault, an E-stop or
an emergency close latch is never ignorable (a name that mentions an
E-stop is refused in the list). ``ClearFaults`` accepts a refused
``CLEAR_ERRORS`` when the errors left are all non-critical. Empty (the
default): every Error is critical.

``Connected`` is tracked per Alpaca ``ClientID``, so one client
disconnecting (ConformU, an operator tool) never disconnects the safety
supervisor. Connecting reads the PAC's status once.

Safety
------
The PAC must be a verified simulator (loopback, and the port registered by
a robofast simulator: :mod:`robofast.hwgate`) unless the config says
``"allow_hardware": true`` **and** the command line passes ``--hardware``.
Loopback alone is not enough: an SSH tunnel puts the real PAC on
``127.0.0.1``. The address is resolved once at startup and checked; the
server connects to that literal address only.

Running
-------
::

    python -m robofast.devices.aqawan_server --config aqawan.json [--hardware]

with a JSON config (``deploy/aqawan.example.json``; ``name`` and
``open_order`` are required, ``pac`` is needed for anything but a loopback
PAC on the default port, the rest are optional)::

    {"name": "aqawan1", "listen": "127.0.0.1:11113",
     "pac": {"host": "127.0.0.1", "port": 22004},
     "open_order": [2, 1],
     "noncritical_errors": ["SmokeAlarmPower", "PanelFansUnderSpd", "DUPS_TVS"],
     "clear_faults_interval": 14.0}

It prints one JSON line, ``{"url": ..., "pac": ...}``, once listening.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import contextlib
import dataclasses
import datetime
import json
import logging
import re
import socket
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from robofast.cancel import stop_task
from robofast.config import load_device_config, require_keys
from robofast.devices.aqawan_pac import (
    SHUTTER_STATES,
    HardwareNotAllowed,
    PACClient,
    PACError,
    PACPreempted,
    PACReadOnly,
    PACRefused,
    PACStatus,
    PACTimeout,
    check_pac_address,
)
from robofast.emergency import PATH as EMERGENCY_PATH
from robofast.emergency import EmergencyConfig, EmergencyGate, parse_body
from robofast.safety import AUTO_CLEAR_PREFIX, mentions_estop

log = logging.getLogger(__name__)

DRIVER_VERSION = "0.1.0"
OPEN, CLOSED, OPENING, CLOSING, ERROR = 0, 1, 2, 3, 4  # ASCOM ShutterState

# Alpaca error numbers.
NOT_IMPLEMENTED = 0x400
INVALID_VALUE = 0x401
NOT_CONNECTED = 0x407
INVALID_OPERATION = 0x40B
ACTION_NOT_IMPLEMENTED = 0x40C
DRIVER_ERROR = 0x500
PAC_REFUSED = 0x501
PAC_TIMEOUT = 0x502


class AlpacaException(Exception):
    def __init__(self, number: int, message: str) -> None:
        super().__init__(message)
        self.number = number


# -- configuration ----------------------------------------------------------------


@dataclass
class PACConfig:
    host: str = "127.0.0.1"
    port: int = 22004
    connect_timeout: float = 2.0
    command_timeout: float = 4.0
    resend_after: float = 2.0  # real PAC: first byte after up to ~0.65 s; it never drops a line
    max_attempts: int = 3
    idle_end: float = 0.3
    #: Spacing and one-session discipline (:class:`PACClient`): the gap
    #: between exchanges, the window before a silent reply is taken, and
    #: how long a command in flight runs before a close cuts it off.
    min_gap: float = 0.0
    reply_window: float = 0.0
    urgent_wait: float = 0.0


@dataclass
class AqawanConfig:
    #: Site values, required (no defaults): the enclosure's name, and its
    #: shutters in opening order (legacy aqawan1 used [2, 1], aqawan2 [1, 2]).
    name: str
    open_order: tuple[int, int]
    pac: PACConfig = field(default_factory=PACConfig)
    #: Must be true (and ``--hardware`` given) for a PAC that is not a
    #: verified simulator (a real one, also through a tunnel).
    allow_hardware: bool = False
    listen: str = "127.0.0.1:11113"
    close_command: str = "CLOSE_SEQUENTIAL"
    lights_off_before_open: bool = True
    #: Per shutter, while it reports OPENING (legacy: 180 s, aqawan.py:195).
    shutter_open_timeout: float = 180.0
    #: After a move is accepted, how long the PAC may still report the old
    #: state; meanwhile ShutterStatus reports the commanded direction.
    start_grace: float = 5.0
    #: STATUS polling period while an open sequence runs.
    poll_interval: float = 1.0
    #: An ``OPEN_SHUTTER_n`` of the open sequence that got no reply in time
    #: (a lone PAC timeout) is not yet a failed open (module doc): STATUS is
    #: read again for up to ``start_grace``, and a shutter that is not
    #: moving is sent the command again, at most this many more times.
    #: n20261215 02:22 UTC: one 4 s timeout on Aqawan 1's OPEN_SHUTTER_1
    #: ended the sequence, and the supervisor held the roof shut 30 min.
    open_command_retries: int = 2
    #: ShutterStatus reuses a STATUS this recent.
    status_max_age: float = 1.0
    #: Bound on each Alpaca request (the supervisor's dome_timeout is 5 s).
    request_timeout: float = 4.5
    #: Doors that must report CLOSED before opening (STATUS keys, e.g.
    #: EntryDoor1, EntryDoor2, PanelDoor). None by default: door state does
    #: not matter for observing (JDE, 2026-10-31).
    interlock_doors: tuple[str, ...] = ()
    #: Refuse to open unless EnclOpMode (when reported) is AUTO.
    require_auto: bool = True
    #: UDP port for Alpaca discovery (32227 is standard); None: off.
    discovery_port: int | None = None
    #: The emergency close channel (:mod:`robofast.emergency`):
    #: ``{"token_sha256": [hex, ...], "log": path}``; None: no such channel.
    emergency_close: dict[str, Any] | None = None
    #: Shadow mode: queries only, every command refused (module doc).
    read_only: bool = False
    #: PAC error names (the tokens of ``GET_ERRORS``, e.g. ``SmokeAlarmPower``,
    #: ``PanelFansUnderSpd``, ``DUPS_TVS``) that do not stop operation: while
    #: the PAC reports Error and *every* error it names is listed here, the
    #: enclosure opens and reads ``open`` (module doc, "Non-critical
    #: errors"). Empty (the default): every PAC Error is critical.
    noncritical_errors: tuple[str, ...] = ()
    #: With ``noncritical_errors``: the ``GET_ERRORS`` text is re-read in the
    #: background once it is ``errors_refresh`` old while the PAC reports
    #: Error, and older than ``errors_max_age`` it no longer counts (the
    #: Error is then critical, as with no text at all).
    errors_refresh: float = 10.0
    errors_max_age: float = 60.0
    #: The routine ``CLEAR_FAULTS`` (module doc, "Routine fault clearing"):
    #: sent every this many seconds, whatever the shutters or the
    #: supervisor's mode, as legacy ``domeControl.py`` did on every pass of
    #: its 14 s loop. None: off. Never sent by a ``read_only`` server.
    clear_faults_interval: float | None = 14.0

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> AqawanConfig:
        d = {k: v for k, v in d.items() if not k.startswith("_")}  # "_note" keys
        names = {f.name for f in dataclasses.fields(cls)}
        unknown = set(d) - names
        if unknown:
            raise ValueError(f"unknown config keys: {sorted(unknown)}")
        require_keys(d, ("name", "open_order"))
        if isinstance(d.get("noncritical_errors"), str):
            raise ValueError("noncritical_errors must be a list of PAC error names")
        pac = d.pop("pac", {})
        pac_names = {f.name for f in dataclasses.fields(PACConfig)}
        if set(pac) - pac_names:
            raise ValueError(f"unknown pac keys: {sorted(set(pac) - pac_names)}")
        for key in ("open_order", "interlock_doors", "noncritical_errors"):
            if key in d:
                d[key] = tuple(d[key])
        cfg = cls(pac=PACConfig(**pac), **d)
        EmergencyConfig.from_dict(cfg.emergency_close)  # validated here
        if sorted(cfg.open_order) != [1, 2]:
            raise ValueError("open_order must be [1, 2] or [2, 1]")
        if cfg.close_command not in ("CLOSE_SEQUENTIAL", "CLOSE_SHUTTERS"):
            raise ValueError("close_command must be CLOSE_SEQUENTIAL or CLOSE_SHUTTERS")
        if cfg.read_only and cfg.emergency_close is not None:
            raise ValueError("read_only: a read-only server cannot offer emergency_close")
        for name in cfg.noncritical_errors:
            if not isinstance(name, str) or not _ERROR_NAME.fullmatch(name):
                raise ValueError(f"noncritical_errors: {name!r} is not a PAC error name")
            if mentions_estop(name):
                raise ValueError(f"noncritical_errors: {name!r} names an E-stop: never ignorable")
        if not 0 < cfg.errors_refresh < cfg.errors_max_age:
            raise ValueError("errors_refresh must be positive and less than errors_max_age")
        if isinstance(cfg.open_command_retries, bool) or not (
            isinstance(cfg.open_command_retries, int) and cfg.open_command_retries >= 0
        ):
            raise ValueError("open_command_retries must be an integer >= 0")
        if cfg.clear_faults_interval is not None and not cfg.clear_faults_interval > 0:
            raise ValueError("clear_faults_interval must be > 0 (or null: off)")
        return cfg

    @property
    def routine_clear(self) -> bool:
        """The routine CLEAR_FAULTS runs (configured, and not a shadow server)."""
        return self.clear_faults_interval is not None and not self.read_only


#: GET_ERRORS tokens (``parse_error_names``).
_ERROR_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_ERROR_DATE = re.compile(r"\d{4}/\d{1,2}/\d{1,2}")
_ERROR_TIME = re.compile(r"[\d:.]+")  # also the PAC's garbled "21:21:3521:21:35"
_ERRORS_SUCCESS = re.compile(r"\s*Success\s*=\s*TRUE\b(.*)", re.IGNORECASE | re.DOTALL)
_SUCCESS_AGAIN = re.compile(r"Success\s*=\s*TRUE\b", re.IGNORECASE)


def parse_error_names(text: str | None) -> tuple[str, ...] | None:
    """The error names in the PAC's ``GET_ERRORS`` reply, in order, each once.

    The real PAC (MINERVA Aqawan 2, 2026-12-05) answers ``Success=TRUE
    <stamp>, DUPS_TVS <stamp>, SmokeAlarmPower <stamp>, ...``, one name and
    timestamp per entry (a time is sometimes garbled, ``21:21:3521:21:35``).
    Dates and times are skipped. ``None`` when the text is missing, is not a
    ``Success=TRUE`` reply, names nothing, or holds anything else (a word
    that is not a name, a ``key=value``): the caller then treats the Error
    as critical.
    """
    if not text:
        return None
    m = _ERRORS_SUCCESS.match(text)
    if m is None:
        return None
    names: list[str] = []
    # Two replies glued together (Aqawan 1, 2026-12-11: "...11:35:59Success=TRUE
    # 2026/12/11,..."): each "Success=TRUE" starts another reply's entries.
    rest = _SUCCESS_AGAIN.sub(" ", m.group(1))
    for tok in re.split(r"[\s,]+", rest):
        if not tok or _ERROR_DATE.fullmatch(tok) or _ERROR_TIME.fullmatch(tok):
            continue
        if not _ERROR_NAME.fullmatch(tok):
            return None
        if tok not in names:
            names.append(tok)
    return tuple(names) or None


# -- the enclosure ------------------------------------------------------------------


def aggregate(
    status: PACStatus, *, sequence: bool, failed: str | None, errors_ok: bool = False
) -> int:
    """One ASCOM ShutterState for the two shutters (see the module doc).

    ``errors_ok``: the PAC's Error is non-critical (every error it names is
    in ``noncritical_errors``), so it does not make an open enclosure
    ``shutterError``. A Fault always does.
    """
    s = status.shutters
    if s == ("CLOSED", "CLOSED"):
        return CLOSED
    if any(x not in SHUTTER_STATES for x in s):
        return ERROR
    if "CLOSING" in s:
        return CLOSING
    if status.fault or (status.error and not errors_ok) or failed:
        return ERROR
    if s == ("OPEN", "OPEN"):
        return OPEN
    if "OPENING" in s or sequence:
        return OPENING
    return ERROR  # one open, one closed, nothing running


class Aqawan:
    """The enclosure logic over a :class:`PACClient`. Runs on one event loop."""

    def __init__(
        self, pac: PACClient, config: AqawanConfig, gate: EmergencyGate | None = None
    ) -> None:
        self.pac = pac
        self.config = config
        #: The emergency close channel and its latch (None: not configured).
        self.gate = gate
        self._status: PACStatus | None = None
        self._status_at = -1e9
        self._status_lock = asyncio.Lock()
        self._sequence: asyncio.Task | None = None
        self._failed: str | None = None
        self._commanded: tuple[int, float] | None = None  # (OPENING/CLOSING, when)
        self._flags = (False, False)
        #: The PAC's GET_FAULTS / GET_ERRORS text while the flag is set.
        self._pac_text: dict[str, str | None] = {"GET_FAULTS": None, "GET_ERRORS": None}
        self._odd_shutters: tuple[str, str] | None = None
        self._background: set[asyncio.Task] = set()
        #: When the GET_ERRORS text was read (noncritical_errors), the read
        #: in flight, and the last classification logged.
        self._errors_at = -1e9
        self._errors_task: asyncio.Task | None = None
        self._errors_noted: tuple[tuple[str, ...] | None, bool] | None = None
        #: The routine CLEAR_FAULTS: the fault still present after the last
        #: one (None: it left none), and the clears that cleared a fault.
        self._persisting: str | None = None
        self._routine_cleared = 0
        self._routine_last: str | None = None
        self._routine_last_at: str | None = None

    # -- status -------------------------------------------------------------

    async def status(self, max_age: float | None = None) -> PACStatus:
        max_age = self.config.status_max_age if max_age is None else max_age
        async with self._status_lock:
            if self._status is None or time.monotonic() - self._status_at > max_age:
                t = time.monotonic()
                st = await self.pac.status()
                self._status, self._status_at = st, t
                self._note_flags(st)
                self._note_shutters(st)
                if (
                    st.error
                    and self.config.noncritical_errors
                    and time.monotonic() - self._errors_at > self.config.errors_refresh
                ):
                    self._refresh_errors()  # in the background
            return self._status

    def _note_flags(self, st: PACStatus) -> None:
        flags = (st.fault, st.error)
        if flags != self._flags:
            self._flags = flags
            if not st.fault:
                self._pac_text["GET_FAULTS"] = None
            if not st.error:
                self._pac_text["GET_ERRORS"] = None
                self._errors_at = -1e9
                self._errors_noted = None
            if st.fault or st.error:
                log.warning(
                    "PAC reports Fault=%s Error=%s (shutters %s)", st.fault, st.error, st.shutters
                )
                self._spawn(self._log_pac_text(st.fault, False))
                if st.error:
                    self._refresh_errors(log_text=True)
            else:
                log.info("PAC Fault and Error cleared")

    def _note_shutters(self, st: PACStatus) -> None:
        """Log, once per distinct value, a shutter string we do not know."""
        odd = st.shutters if any(x not in SHUTTER_STATES for x in st.shutters) else None
        if odd is not None and odd != self._odd_shutters:
            log.warning(
                "PAC reports unrecognised shutter state Shutter1=%r Shutter2=%r"
                " (treated as shutterError); raw STATUS: %s",
                st.raw.get("Shutter1"),
                st.raw.get("Shutter2"),
                st.raw,
            )
        self._odd_shutters = odd

    async def _log_pac_text(self, fault: bool, error: bool) -> None:
        for flag, command in ((fault, "GET_FAULTS"), (error, "GET_ERRORS")):
            if flag:
                try:
                    text = await self.pac.command(command)
                except PACError as exc:
                    log.warning("PAC %s failed: %s", command, exc)
                    continue
                log.warning("PAC %s: %s", command, text)
                if self._flags[0 if command == "GET_FAULTS" else 1]:
                    self._pac_text[command] = text
                    if command == "GET_ERRORS":
                        self._errors_at = time.monotonic()

    # -- non-critical errors ------------------------------------------------

    def _refresh_errors(self, *, log_text: bool = False) -> asyncio.Task:
        """Read GET_ERRORS (and log it: ``log_text``, or no text yet) unless
        a read is already in flight; return that read."""
        task = self._errors_task
        if task is None or task.done():
            if log_text or self._pac_text["GET_ERRORS"] is None:
                task = asyncio.ensure_future(self._log_pac_text(False, True))
            else:
                task = asyncio.ensure_future(self._read_errors())
            self._errors_task = task
            self._background.add(task)
            task.add_done_callback(self._background.discard)
        return task

    async def _read_errors(self) -> None:
        try:
            text = await self.pac.command("GET_ERRORS")
        except PACError as exc:
            log.warning("PAC GET_ERRORS failed: %s", exc)
            return
        if self._flags[1]:
            self._pac_text["GET_ERRORS"] = text
            self._errors_at = time.monotonic()

    async def _errors_ok(self, st: PACStatus, *, fresh: bool = False) -> tuple[str, ...] | None:
        """The PAC's error names if its Error is non-critical: set, and every
        error it names in ``noncritical_errors``; else None (no Error, none
        configured, or the Error counts as critical).

        Waits (bounded) for a GET_ERRORS read when there is no current text
        (or, ``fresh``, when it is older than ``errors_refresh``). Text that
        is missing, older than ``errors_max_age``, unparseable or names any
        other error: critical.
        """
        cfg = self.config
        if not (st.error and cfg.noncritical_errors):
            return None
        age = time.monotonic() - self._errors_at
        if (
            self._pac_text["GET_ERRORS"] is None
            or age > cfg.errors_max_age
            or (fresh and age > cfg.errors_refresh)
        ):
            task = self._refresh_errors()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), cfg.pac.command_timeout)
        return self._classify_errors()

    def _classify_errors(self) -> tuple[str, ...] | None:
        """From the current GET_ERRORS text, without waiting (``_errors_ok``)."""
        cfg = self.config
        if not (self._flags[1] and cfg.noncritical_errors):
            return None
        text = self._pac_text["GET_ERRORS"]
        if text is None or time.monotonic() - self._errors_at > cfg.errors_max_age:
            names = None
            ok = False
            why = "GET_ERRORS text missing or stale"
        else:
            names = parse_error_names(text)
            ok = names is not None and set(names) <= set(cfg.noncritical_errors)
            why = "unparseable GET_ERRORS text" if names is None else "not all non-critical"
        noted = (names, ok)
        if noted != self._errors_noted:
            self._errors_noted = noted
            if ok:
                log.warning(
                    "PAC Error is non-critical (%s, all in noncritical_errors): operating",
                    ", ".join(names or ()),
                )
            else:
                critical = sorted(set(names or ()) - set(cfg.noncritical_errors))
                log.warning(
                    "PAC Error is critical (%s%s)",
                    why,
                    f": {', '.join(critical)}" if critical else "",
                )
        return names if ok else None

    # -- routine CLEAR_FAULTS (legacy domeControl.py) ------------------------

    async def routine_clear_loop(self) -> None:
        """:meth:`routine_clear` every ``clear_faults_interval`` (less the
        time it took, as legacy's loop slept), until cancelled."""
        interval = self.config.clear_faults_interval
        assert interval is not None
        log.info("routine CLEAR_FAULTS every %g s (legacy domeControl.py)", interval)
        failed: str | None = None
        while True:
            t0 = time.monotonic()
            try:
                await self.routine_clear()
            except asyncio.CancelledError:
                raise
            except PACError as exc:  # the PAC is not answering: once per change
                if str(exc) != failed:
                    log.warning("routine CLEAR_FAULTS: %s", exc)
                failed = str(exc)
            except Exception:  # never let the loop die
                log.exception("routine CLEAR_FAULTS failed")
            else:
                failed = None
            await asyncio.sleep(max(interval - (time.monotonic() - t0), 0.0))

    async def routine_clear(self) -> None:
        """Send ``CLEAR_FAULTS`` once, as legacy MINERVA did on every pass of
        its dome loop, and judge what it left.

        It moves nothing, so it goes out whatever the shutters, an open
        sequence or the supervisor's mode. A fault the PAC had latched and
        that is gone afterwards is logged (once per clear that cleared
        something) and counted on the fault channel's ``routine_clear``. A
        fault still present afterwards -- the PAC refused the clear, its
        reply names an E-stop (legacy's test: ``'Estop' in response``), or
        ``STATUS`` still reports Fault -- is *persisting*: the fault channel
        reports it (an E-stop as ``estop``) until a later routine clear
        leaves no fault, even if ``STATUS`` drops the flag in between, and
        it is logged once per change. Never ``CLEAR_ERRORS`` (legacy sent
        only ``CLEAR_FAULTS``; errors are ``ClearFaults``' and
        ``noncritical_errors``' business), never the emergency close latch.

        ``before`` is read fresh, not from the status cache: a latch that came
        after a cached reading (up to ``status_max_age`` old) would otherwise
        be cleared without being counted or logged.
        """
        before = await self.status(max_age=0)
        what = self._pac_text["GET_FAULTS"] if before.fault else None
        if before.fault and what is None:
            with contextlib.suppress(PACError):
                what = await self.pac.command("GET_FAULTS")
        reply: str | None = None
        refused: str | None = None
        try:
            reply = await self.pac.action("CLEAR_FAULTS")
        except PACRefused as exc:
            refused = exc.reason or "(no reason given)"
        except PACPreempted:
            return  # a close or STOP went first; next period
        finally:
            self._invalidate()
        after = await self.status(max_age=0)
        persisting: str | None = None
        if refused is not None:
            persisting = f"CLEAR_FAULTS refused: {refused}"
        elif mentions_estop(reply):
            persisting = f"CLEAR_FAULTS answered {reply}"
        elif after.fault:
            text = None
            with contextlib.suppress(PACError):
                text = await self.pac.command("GET_FAULTS")
            persisting = f"Fault still reported after CLEAR_FAULTS ({text or 'no text'})"
        if before.fault and persisting is None:
            self._routine_cleared += 1
            self._routine_last = what or "Fault (no text)"
            self._routine_last_at = datetime.datetime.now(datetime.UTC).isoformat(
                timespec="seconds"
            )
            log.warning(
                "routine CLEAR_FAULTS cleared the PAC's latched fault (%s); clear #%d",
                self._routine_last,
                self._routine_cleared,
            )
        self._note_persisting(persisting, what)

    def _note_persisting(self, persisting: str | None, what: str | None = None) -> None:
        was = self._persisting
        self._persisting = persisting
        if persisting is not None:
            estop = mentions_estop(persisting) or mentions_estop(what)
            if was is None or mentions_estop(was) != estop:
                log.error(
                    "PAC fault persists after routine CLEAR_FAULTS: %s (%s)%s",
                    persisting,
                    what or "no fault text",
                    "; an E-STOP is still engaged: it must be released at the enclosure"
                    if estop
                    else "",
                )
        elif was is not None:
            log.warning("PAC fault no longer persists (was: %s)", was)

    def _routine_report(self) -> dict[str, Any]:
        return {
            "interval": self.config.clear_faults_interval,
            "cleared": self._routine_cleared,
            "last_cleared": self._routine_last,
            "last_cleared_at": self._routine_last_at,
            "persisting": self._persisting,
        }

    async def faults(self) -> dict[str, Any]:
        """The fault channel: Fault/Error flags, the PAC's text, the shutters."""
        st = await self.status()
        faults = self._pac_text["GET_FAULTS"] if st.fault else None
        persisting = self._persisting
        if persisting is not None and (faults is None or persisting not in faults):
            # Still present after the last routine clear: reported until a
            # later one leaves no fault, whatever STATUS says meanwhile.
            faults = persisting if faults is None else f"{faults}; {persisting}"
        latched = None if self.gate is None else self.gate.describe()
        if latched is not None:
            # An emergency close is latched as a fault (robofast.emergency).
            faults = latched if faults is None else f"{faults}; {latched}"
        ok = await self._errors_ok(st)  # None unless noncritical_errors
        errors = self._pac_text["GET_ERRORS"] if st.error else None
        pac_faults = self._pac_text["GET_FAULTS"] if st.fault else None
        out = {
            "fault": st.fault or latched is not None or persisting is not None,
            "error": st.error,
            "faults": faults,
            "errors": errors,
            # The PAC's own text names an emergency stop: never auto-cleared.
            "estop": mentions_estop(pac_faults)
            or mentions_estop(errors)
            or mentions_estop(persisting),
            "shutters": list(st.shutters),
        }
        if self.config.routine_clear:
            out["routine_clear"] = self._routine_report()
        if self.config.noncritical_errors:
            out["errors_noncritical"] = ok is not None
            out["error_names"] = list(parse_error_names(errors) or ()) if errors is not None else []
        if self.gate is not None:
            out["emergency_close"] = self.gate.latched
        out["pac"] = pac_values(st, time.monotonic() - self._status_at)
        return out

    async def clear_faults(self, note: str, *, auto: bool = False) -> str:
        """Privileged at the owner (an operator, or the supervisor's
        ``fault_auto_clear`` policy): clear the PAC's faults and errors, but
        only with the enclosure closed."""
        st = await self.status(max_age=0)
        if st.shutters != ("CLOSED", "CLOSED") or self.sequence_running:
            raise AlpacaException(
                INVALID_OPERATION,
                f"not clearing faults: enclosure not closed (shutters {st.shutters})",
            )
        if auto:
            # Defence in depth for the supervisor's policy: never an E-stop,
            # never an operator's emergency close latch.
            texts = (
                self._pac_text["GET_FAULTS"] if st.fault else None,
                self._pac_text["GET_ERRORS"] if st.error else None,
                self._persisting,
            )
            if any(mentions_estop(t) for t in texts):
                raise AlpacaException(
                    INVALID_OPERATION,
                    f"not auto-clearing an E-stop ({'; '.join(filter(None, texts))})",
                )
            if self.gate is not None and self.gate.latched:
                raise AlpacaException(
                    INVALID_OPERATION, "not auto-clearing an emergency close latch"
                )
        log.warning(
            "ClearFaults requested (%s); PAC Fault=%s Error=%s",
            note or "no note",
            st.fault,
            st.error,
        )
        try:
            replies = [await self.pac.action("CLEAR_FAULTS")]
            try:
                replies.append(await self.pac.action("CLEAR_ERRORS"))
            except PACRefused as exc:
                # The PAC refuses while an error is still present (MINERVA's
                # broken smoke-alarm supply, 2026-12-07): fine if what is left
                # is non-critical.
                if not self.config.noncritical_errors:
                    raise
                self._invalidate()
                after = await self.status(max_age=0)
                left = await self._errors_ok(after, fresh=True)
                if after.error and left is None:
                    raise
                replies.append(
                    f"{exc}; remaining errors are non-critical ({', '.join(left or ())})"
                )
        finally:
            self._invalidate()
        if self.gate is not None and self.gate.clear(note or "ClearFaults"):
            replies.append("emergency close latch cleared")
        st = await self.status(max_age=0)
        log.warning("after ClearFaults: PAC Fault=%s Error=%s", st.fault, st.error)
        if not st.fault and not any(mentions_estop(r) for r in replies):
            self._note_persisting(None)  # CLEAR_FAULTS went through and left none
        return "; ".join(replies)

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _invalidate(self) -> None:
        self._status_at = -1e9

    @property
    def sequence_running(self) -> bool:
        return self._sequence is not None and not self._sequence.done()

    async def shutter_status(self) -> int:
        st = await self.status()
        ok = await self._errors_ok(st)
        state = aggregate(
            st, sequence=self.sequence_running, failed=self._failed, errors_ok=ok is not None
        )
        if self._commanded is not None:
            direction, at = self._commanded
            target = "OPENING" if direction == OPENING else "CLOSING"
            if (
                time.monotonic() - at > self.config.start_grace
                or target in st.shutters
                or state == (OPEN if direction == OPENING else CLOSED)
            ):
                # Expired, or the PAC has acknowledged the move: from now on
                # its own report counts (so a late, contrary motion shows).
                self._commanded = None
            elif direction == OPENING and state == CLOSED:
                return OPENING  # accepted; the PAC has not reported it yet
            elif direction == CLOSING and state in (OPEN, OPENING):
                return CLOSING
        return state

    # -- commands -----------------------------------------------------------

    def _refusal(self, st: PACStatus, errors_ok: bool = False) -> str | None:
        latched = None if self.gate is None else self.gate.describe()
        if latched is not None:
            return f"{latched} (ClearFaults, with the enclosure closed, releases it)"
        if st.fault or (st.error and not errors_ok):
            return f"PAC reports Fault={st.fault} Error={st.error}"
        if self._persisting is not None:
            return f"PAC fault persists after routine CLEAR_FAULTS ({self._persisting})"
        for door in self.config.interlock_doors:
            value = st.raw.get(door, "")
            if value.upper() != "CLOSED":
                return f"{door} is {value or 'unknown'}"
        if self.config.require_auto and st.op_mode is not None and st.op_mode != "AUTO":
            return f"enclosure in {st.op_mode} mode"
        if any(x not in SHUTTER_STATES for x in st.shutters):
            return f"unexpected shutter state {st.shutters}"
        return None

    async def open(self) -> None:
        if self.sequence_running:
            return
        st = await self.status()  # at most status_max_age old
        ok = await self._errors_ok(st, fresh=True)
        refusal = self._refusal(st, errors_ok=ok is not None)
        if refusal:
            raise AlpacaException(INVALID_OPERATION, f"not opening: {refusal}")
        if st.shutters == ("OPEN", "OPEN"):
            return
        self._failed = None
        first = next(n for n in self.config.open_order if st.shutter(n) != "OPEN")
        if st.shutter(first) != "OPENING":
            await self._command_open(first)
        self._commanded = (OPENING, time.monotonic())
        self._sequence = asyncio.ensure_future(self._open_sequence(first))

    async def _command_open(self, n: int) -> None:
        log.info("opening shutter %d", n)
        try:
            await self.pac.action(f"OPEN_SHUTTER_{n}")
        finally:
            self._invalidate()

    async def _open_sequence(self, first: int) -> None:
        try:
            if self.config.lights_off_before_open:
                # Legacy turned the lights off before opening (aqawan.py:243);
                # here it follows the first open command, so OpenShutter
                # returns quickly. A failure is logged, not fatal (as legacy).
                try:
                    await self.pac.action("LIGHTS_OFF")
                except PACError as exc:
                    log.error("could not turn off the lights: %s", exc)
            for n in self.config.open_order:
                if n != first:
                    st = await self._poll_status()
                    if st.shutter(n) == "OPEN":
                        continue
                    if self._sequence is not asyncio.current_task():
                        # A close or abort cancelled this sequence and the
                        # cancel was lost: never open after it.
                        log.warning("open sequence superseded; not opening shutter %d", n)
                        return
                    if st.shutter(n) != "OPENING" and not await self._command_open_retrying(n):
                        return
                await self._wait_open(n)
            log.info("both shutters open")
        except asyncio.CancelledError:
            log.info("open sequence cancelled")
            raise
        except Exception as exc:
            self._failed = str(exc)
            log.error("open sequence failed: %s", exc)

    async def _command_open_retrying(self, n: int) -> bool:
        """``OPEN_SHUTTER_n`` from the open sequence: a lone PAC timeout is
        not a failed open (module doc). After one, STATUS is read again for
        up to ``start_grace``: a shutter that is moving (or open) took the
        command; one that is not is sent it again, at most
        ``open_command_retries`` times. Any other error (a refusal, a
        fault) and the last timeout stop the sequence as before; all of it
        is bounded by ``shutter_open_timeout``. False: the sequence was
        superseded (a close) meanwhile, and nothing more is sent."""
        cfg = self.config
        async with asyncio.timeout(cfg.shutter_open_timeout):
            return await self._command_open_retries(n)

    async def _command_open_retries(self, n: int) -> bool:
        cfg = self.config
        for attempt in range(cfg.open_command_retries + 1):
            try:
                await self._command_open(n)
                return True
            except PACTimeout as exc:
                if attempt == cfg.open_command_retries:
                    raise
                log.warning(
                    "OPEN_SHUTTER_%d: %s; re-reading STATUS before sending it again", n, exc
                )
            t0 = time.monotonic()
            while True:
                st = await self._poll_status()
                if st.fault or (st.error and await self._errors_ok(st) is None):
                    raise PACError(f"PAC Fault/Error while opening shutter {n}")
                state = st.shutter(n)
                if state in ("OPENING", "OPEN"):
                    log.info("shutter %d is %s: the timed-out command was taken", n, state)
                    return True
                if state != "CLOSED":
                    raise PACError(f"shutter {n} is {state} after its open command timed out")
                if time.monotonic() - t0 >= cfg.start_grace:
                    break
                await asyncio.sleep(cfg.poll_interval)
            if self._sequence is not asyncio.current_task():
                log.warning("open sequence superseded; not opening shutter %d again", n)
                return False
            log.warning("shutter %d still CLOSED: sending OPEN_SHUTTER_%d again", n, n)
        return True  # not reached: the last attempt returns or raises

    async def _poll_status(self) -> PACStatus:
        """A fresh STATUS, retried (bounded by the caller's deadline)."""
        while True:
            try:
                return await self.status(max_age=0)
            except PACError as exc:
                log.warning("STATUS during open sequence failed: %s", exc)
                await asyncio.sleep(self.config.poll_interval)

    async def _wait_open(self, n: int) -> None:
        cfg = self.config
        t0 = time.monotonic()
        async with asyncio.timeout(cfg.shutter_open_timeout):
            while True:
                st = await self._poll_status()
                state = st.shutter(n)
                if st.fault or (st.error and await self._errors_ok(st) is None):
                    raise PACError(f"PAC Fault/Error while opening shutter {n}")
                if state == "OPEN":
                    log.info("shutter %d open after %.1f s", n, time.monotonic() - t0)
                    return
                if state == "CLOSED" and time.monotonic() - t0 < cfg.start_grace:
                    pass  # not started yet
                elif state != "OPENING":
                    raise PACError(f"shutter {n} is {state} while opening")
                await asyncio.sleep(cfg.poll_interval)

    async def _cancel_sequence(self) -> None:
        task, self._sequence = self._sequence, None
        if task is not None and not task.done():
            # Bounded, passing our own cancellation on; a sequence that
            # outlives its cancel opens nothing more (_open_sequence).
            await stop_task(task, 1.0)

    async def close(self) -> None:
        await self._cancel_sequence()
        self._failed = None
        try:
            await self.pac.action(self.config.close_command)
        except PACRefused:
            st = await self.status(max_age=0)
            if st.shutters == ("CLOSED", "CLOSED"):
                log.info("%s refused, but both shutters are closed", self.config.close_command)
                return
            raise
        finally:
            self._invalidate()
        self._commanded = (CLOSING, time.monotonic())
        log.info("closing (%s)", self.config.close_command)

    async def close_request(self, wait: float) -> None:
        """``CloseShutter``: :meth:`close`, answered within ``wait``. ASCOM's
        CloseShutter is asynchronous, so a close whose PAC exchange is still
        running then is not a failure: it carries on in the background,
        ShutterStatus reports ``shutterClosing`` (then what the PAC says),
        and a later failure is ``shutterError``. Cancelling it at the
        request's deadline (as before) could leave the roof open after a
        close the caller was told had failed (2026-12-14 21:32: the PAC took
        a final CLOSE_SEQUENTIAL 0.18 s after the client gave up)."""
        task = asyncio.ensure_future(self.close())
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        done, _ = await asyncio.wait({task}, timeout=wait)
        if done:
            return task.result()
        log.warning("CloseShutter: the PAC exchange is still running after %.1f s; "
                    "it carries on (ASCOM CloseShutter is asynchronous)", wait)  # fmt: skip
        self._commanded = (CLOSING, time.monotonic())
        task.add_done_callback(self._late_close)

    def _late_close(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            log.info("CloseShutter: the close went through after the request was answered")
            return
        self._failed = f"close: {exc}"
        self._commanded = None
        log.error("CloseShutter failed after the request was answered: %s", exc)

    async def abort(self) -> None:
        await self._cancel_sequence()
        try:
            await self.pac.action("STOP")
        finally:
            self._invalidate()
            self._commanded = None
        # What a stopped shutter reports is not known yet: read it back and
        # log it (an unknown string is shutterError, and logged as such).
        try:
            st = await self.status(max_age=0)
        except PACError as exc:
            log.warning("STATUS after STOP failed: %s", exc)
        else:
            log.info("after STOP: Shutter1=%r Shutter2=%r", st.shutter1, st.shutter2)

    async def heartbeat(self) -> str:
        return await self.pac.action("HEARTBEAT")

    async def shutdown(self) -> None:
        await self._cancel_sequence()
        tasks = list(self._background)
        for t in tasks:
            t.cancel()
        if tasks:
            # Let them finish cancelling (the routine clear loop, a PAC read)
            # before the loop stops.
            await asyncio.wait(tasks, timeout=2.0)
        close = getattr(self.pac, "close", None)
        if close is not None:
            await close()


# -- Alpaca over HTTP ------------------------------------------------------------------

COMMON_NAMES = frozenset(
    {
        "connected",
        "connecting",
        "connect",
        "disconnect",
        "description",
        "driverinfo",
        "driverversion",
        "interfaceversion",
        "name",
        "supportedactions",
    }
)
CAN = {
    "canfindhome": False,
    "canpark": False,
    "cansetaltitude": False,
    "cansetazimuth": False,
    "cansetpark": False,
    "cansetshutter": True,
    "canslave": False,
    "cansyncazimuth": False,
}
NOT_IMPLEMENTED_GET = frozenset({"altitude", "azimuth"})
NOT_IMPLEMENTED_PUT = frozenset(
    {
        "findhome",
        "park",
        "setpark",
        "slewtoaltitude",
        "slewtoazimuth",
        "synctoazimuth",
        "commandblind",
        "commandbool",
        "commandstring",
    }
)


def _snake(name: str) -> str:
    """``EnclExhaustTemp`` -> ``encl_exhaust`` (a trailing ``Temp`` dropped)."""
    name = name[:-4] if name.endswith("Temp") and len(name) > 4 else name
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def pac_values(st: PACStatus, age: float) -> dict[str, Any]:
    """A STATUS's readings for telemetry (the ``Faults`` reply's ``pac``):
    the enclosure's sensors and switches, not its shutters (the shutter
    state is the Dome's own) nor its bookkeeping (version, uptime,
    heartbeat countdown)."""
    return {
        "temperatures": {_snake(k): v for k, v in st.temperatures.items()},
        "humidity": st.humidity,
        "doors": {
            "entry1": st.entry_door1,
            "entry2": st.entry_door2,
            "panel": st.panel_door,
        },
        "fault": st.fault,
        "error": st.error,
        "op_mode": st.op_mode,
        "lights_on": st.lights_on,
        "age": round(max(0.0, age), 3),
    }


ACTIONS = ("Heartbeat", "Status", "Faults", "GetFaults", "GetErrors", "ClearFaults")
MAX_BODY = 1 << 16
UINT32_MAX = 2**32 - 1


def _alpaca(value: Any = None, *, ctid: int = 0, stid: int = 0, err: int = 0, msg: str = ""):
    body: dict[str, Any] = {
        "ClientTransactionID": ctid,
        "ServerTransactionID": stid,
        "ErrorNumber": err,
        "ErrorMessage": msg,
    }
    if value is not None:
        body["Value"] = value
    return body


class _BadRequest(Exception):
    pass


def _uint32(text: str | None) -> int:
    try:
        n = int(text or 0)
    except ValueError:
        return 0
    return n if 0 <= n <= UINT32_MAX else 0


def _bool_param(params: dict[str, str], name: str) -> bool:
    if name not in params:
        raise _BadRequest(f"missing parameter {name}")
    v = params[name].strip().lower()
    if v not in ("true", "false"):
        raise _BadRequest(f"{name}={params[name]!r} is not a boolean")
    return v == "true"


class _Handler(BaseHTTPRequestHandler):
    server: AqawanServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet
        log.debug("%s " + fmt, self.address_string(), *args)

    def _send(self, code: int, body: Any, ctype: str = "application/json") -> None:
        data = (json.dumps(body) if ctype == "application/json" else str(body)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self._dispatch()

    def do_PUT(self) -> None:
        self._dispatch()

    def _dispatch(self) -> None:
        url = urlparse(self.path)
        query = parse_qs(url.query, keep_blank_values=True)
        if self.command == "GET":
            # GET parameter names are case-insensitive.
            params = {k.lower(): v[0] for k, v in query.items()}
        else:
            # PUT form parameter names are case-sensitive (Alpaca spec).
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                self._send(413, "request body too large", "text/plain")
                self.close_connection = True
                return
            raw = self.rfile.read(n) if n else b""
            body = raw.decode("utf-8", "replace")
            params = {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}
        parts = [p for p in url.path.split("/") if p]
        lower = [p.lower() for p in parts]
        srv = self.server
        if url.path.rstrip("/") == EMERGENCY_PATH:
            if self.command != "PUT":
                self._send(405, {"ok": False, "error": "PUT only"})
                return
            code, answer = srv.emergency_close(
                self.headers.get("Authorization"), raw, self.client_address[0]
            )
            self._send(code, answer)
            return
        if lower[:1] == ["management"] and self.command == "GET":
            ctid = _uint32(params.get("clienttransactionid"))
            value = srv.management(lower[1:])
            if value is None:
                self._send(400, f"unknown management path {url.path}", "text/plain")
            else:
                self._send(200, _alpaca(value, ctid=ctid, stid=srv.next_stid()))
            return
        if lower[:1] == ["setup"]:
            self._send(200, srv.setup_page(), "text/html")
            return
        # Alpaca URL elements are lower case; anything else is a bad request.
        if parts != lower or len(lower) != 5 or lower[:3] != ["api", "v1", "dome"]:
            self._send(400, f"unknown path {url.path}", "text/plain")
            return
        if lower[3] != "0":
            self._send(400, f"no dome device number {parts[3]}", "text/plain")
            return
        member = lower[4]
        get = (lambda k: params.get(k.lower())) if self.command == "GET" else params.get
        ctid = _uint32(get("ClientTransactionID"))
        client = _uint32(get("ClientID"))
        stid = srv.next_stid()
        try:
            value = srv.member(self.command, member, params, client)
        except _BadRequest as exc:
            self._send(400, str(exc), "text/plain")
            return
        except AlpacaException as exc:
            self._send(200, _alpaca(ctid=ctid, stid=stid, err=exc.number, msg=str(exc)))
            return
        except Exception as exc:  # never a traceback to the client
            log.exception("%s %s", self.command, member)
            self._send(200, _alpaca(ctid=ctid, stid=stid, err=DRIVER_ERROR, msg=repr(exc)))
            return
        self._send(200, _alpaca(value, ctid=ctid, stid=stid))


class AqawanServer(ThreadingHTTPServer):
    """The Alpaca server. The PAC client and enclosure logic live on a
    private event loop thread; HTTP requests (threads) submit to it."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, config: AqawanConfig, *, hardware: bool = False) -> None:
        allow = config.allow_hardware and hardware
        if config.allow_hardware != hardware:
            log.info(
                "hardware use needs allow_hardware in the config AND --hardware;"
                " only a verified simulator PAC is allowed now"
            )
        self.pac_ip = check_pac_address(config.pac.host, config.pac.port, allow_hardware=allow)
        if allow:
            log.warning("HARDWARE MODE: PAC at %s:%d", self.pac_ip, config.pac.port)
        if config.read_only:
            log.warning("READ-ONLY: only STATUS, GET_FAULTS and GET_ERRORS go to the PAC")
        host, _, port = config.listen.rpartition(":")
        super().__init__((host, int(port)), _Handler)
        self.config = config
        self._allow = allow
        self._stid = 0
        self._stid_lock = threading.Lock()
        self._clients: set[int] = set()
        self._clients_lock = threading.Lock()
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(
            target=self._loop.run_forever, name="aqawan-loop", daemon=True
        )
        self._http_thread: threading.Thread | None = None
        self._discovery: _Discovery | None = None
        self.aqawan: Aqawan = self._run_sync(self._build())

    async def _build(self) -> Aqawan:
        p = self.config.pac
        pac = PACClient(
            self.pac_ip,
            p.port,
            allow_hardware=self._allow,
            connect_timeout=p.connect_timeout,
            command_timeout=p.command_timeout,
            resend_after=p.resend_after,
            max_attempts=p.max_attempts,
            idle_end=p.idle_end,
            read_only=self.config.read_only,
            min_gap=p.min_gap,
            reply_window=p.reply_window,
            urgent_wait=p.urgent_wait,
        )
        ecfg = EmergencyConfig.from_dict(self.config.emergency_close)
        return Aqawan(pac, self.config, None if ecfg is None else EmergencyGate(ecfg))

    def _run_sync(self, coro: Awaitable[Any]) -> Any:
        if not self._loop_thread.is_alive():
            self._loop_thread.start()
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(10)  # type: ignore[arg-type]

    @property
    def address(self) -> str:
        host, port = self.server_address[:2]
        return f"{host}:{port}"

    def next_stid(self) -> int:
        with self._stid_lock:
            self._stid = self._stid % UINT32_MAX + 1
            return self._stid

    def handle_error(self, request: Any, client_address: Any) -> None:
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)

    # -- calls onto the loop ---------------------------------------------------

    def _call(self, fn: Callable[[], Awaitable[Any]], what: str) -> Any:
        fut = asyncio.run_coroutine_threadsafe(fn(), self._loop)  # type: ignore[arg-type]
        try:
            return fut.result(self.config.request_timeout)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            raise AlpacaException(
                PAC_TIMEOUT, f"{what}: no answer within {self.config.request_timeout} s"
            ) from None
        except AlpacaException:
            raise
        except PACReadOnly as exc:
            log.warning("%s: %s", what, exc)
            raise AlpacaException(INVALID_OPERATION, str(exc)) from None
        except PACPreempted as exc:
            # A close (or other priority command) took the channel on
            # purpose; the caller is told, but it is not a fault.
            log.info("%s: %s", what, exc)
            raise AlpacaException(DRIVER_ERROR, str(exc)) from None
        except PACRefused as exc:
            log.error("%s: %s", what, exc)
            raise AlpacaException(PAC_REFUSED, str(exc)) from None
        except PACTimeout as exc:
            log.error("%s: %s", what, exc)
            raise AlpacaException(PAC_TIMEOUT, str(exc)) from None
        except PACError as exc:
            log.error("%s: %s", what, exc)
            raise AlpacaException(DRIVER_ERROR, str(exc)) from None
        except concurrent.futures.CancelledError:
            raise AlpacaException(DRIVER_ERROR, f"{what}: cancelled") from None

    # -- the emergency close channel (robofast.emergency) ------------------------

    def emergency_close(
        self, authorization: str | None, body: bytes, peer: str
    ) -> tuple[int, dict[str, Any]]:
        """Close, for a holder of an emergency token; latch it. Nothing on
        this path can open."""
        gate = self.aqawan.gate
        if gate is None:
            return 404, {"ok": False, "error": "no emergency close channel configured"}
        if not gate.authorized(authorization):
            log.warning("emergency close from %s refused: bad or missing token", peer)
            return 401, {"ok": False, "error": "not authorized"}
        who = parse_body(body)
        try:
            self._call(self.aqawan.close, "EmergencyClose")
        except AlpacaException as exc:
            gate.record({**who, "peer": peer, "ok": False, "error": str(exc)})
            return 502, {"ok": False, "error": f"close failed: {exc}"}
        entry = gate.record({**who, "peer": peer, "ok": True})
        try:
            shutter = self._call(self.aqawan.shutter_status, "ShutterStatus")
        except AlpacaException:
            shutter = None
        return 200, {"ok": True, "closing": True, "shutter": shutter, "latched": entry}

    # -- management ---------------------------------------------------------------

    def management(self, tail: list[str]) -> Any:
        if tail == ["apiversions"]:
            return [1]
        if tail == ["v1", "description"]:
            return {
                "ServerName": f"robofast Aqawan ({self.config.name})",
                "Manufacturer": "robofast",
                "ManufacturerVersion": DRIVER_VERSION,
                "Location": self.config.name,
            }
        if tail == ["v1", "configureddevices"]:
            return [
                {
                    "DeviceName": f"{self.config.name} enclosure",
                    "DeviceType": "Dome",
                    "DeviceNumber": 0,
                    "UniqueID": f"robofast-aqawan-{self.config.name}-dome-0",
                }
            ]
        return None

    def setup_page(self) -> str:
        return (
            "<!doctype html><html><head><meta charset='utf-8'><title>Aqawan</title></head>"
            f"<body><h1>robofast Aqawan: {self.config.name}</h1>"
            "<p>Configured from its JSON file; nothing to set here.</p></body></html>"
        )

    # -- device members ------------------------------------------------------------

    def connected(self, client: int) -> bool:
        with self._clients_lock:
            return client in self._clients

    def _set_connected(self, client: int, value: bool) -> None:
        if value:
            if not self.connected(client):
                self._call(lambda: self.aqawan.status(max_age=0), "Connect")
                with self._clients_lock:
                    self._clients.add(client)
        else:
            with self._clients_lock:
                self._clients.discard(client)

    def member(self, verb: str, member: str, params: dict[str, str], client: int) -> Any:
        cfg = self.config
        if verb == "PUT":
            if member == "connected":
                self._set_connected(client, _bool_param(params, "Connected"))
                return None
            if member in ("connect", "disconnect"):
                self._set_connected(client, member == "connect")
                return None
        elif member in COMMON_NAMES and member not in ("connect", "disconnect"):
            return {
                "connected": self.connected(client),
                "connecting": False,
                "description": f"Aqawan roll-off enclosure {cfg.name} (two shutters, PAC)",
                "driverinfo": "robofast.devices.aqawan_server: Alpaca Dome for the Aqawan PAC",
                "driverversion": DRIVER_VERSION,
                "interfaceversion": 3,
                "name": f"robofast Aqawan {cfg.name}",
                "supportedactions": list(ACTIONS),
            }[member]
        if member in COMMON_NAMES:
            raise _BadRequest(f"{verb} {member} is not allowed")
        if verb == "GET" and member in CAN:
            return CAN[member]
        if member in ("connect", "disconnect", "action") and verb == "GET":
            raise _BadRequest(f"{member} is a PUT method")

        if not self.connected(client):
            raise AlpacaException(NOT_CONNECTED, f"{member}: not connected")
        a = self.aqawan
        if verb == "GET":
            if member == "shutterstatus":
                return self._call(a.shutter_status, "ShutterStatus")
            if member in ("athome", "atpark", "slaved"):
                return False
            if member == "slewing":
                # IDomeV3: true while any part moves, the shutter included.
                return self._call(a.shutter_status, "Slewing") in (OPENING, CLOSING)
            if member == "devicestate":
                return self._device_state()
            if member in NOT_IMPLEMENTED_GET:
                raise AlpacaException(NOT_IMPLEMENTED, f"{member} is not implemented")
            return self._unknown(verb, member)
        # PUT
        if self.config.read_only and member in ("openshutter", "closeshutter", "abortslew"):
            raise AlpacaException(INVALID_OPERATION, f"{member}: this server is read-only")
        if member == "openshutter":
            return self._call(a.open, "OpenShutter")
        if member == "closeshutter":
            wait = max(0.5, self.config.request_timeout - 0.5)
            return self._call(lambda: a.close_request(wait), "CloseShutter")
        if member == "abortslew":
            return self._call(a.abort, "AbortSlew")
        if member == "slaved":
            if _bool_param(params, "Slaved"):
                raise AlpacaException(NOT_IMPLEMENTED, "Slaved: this enclosure cannot slave")
            return None
        if member == "action":
            return self._action(params.get("Action", ""), params.get("Parameters", ""), client)
        if member in NOT_IMPLEMENTED_PUT:
            raise AlpacaException(NOT_IMPLEMENTED, f"{member} is not implemented")
        return self._unknown(verb, member)

    @staticmethod
    def _unknown(verb: str, member: str) -> Any:
        raise _BadRequest(f"{verb} {member}: no such member")

    def _action(self, name: str, parameters: str, client: int) -> str:
        a = self.aqawan
        key = name.lower()
        if self.config.read_only and key in ("heartbeat", "clearfaults"):
            raise AlpacaException(INVALID_OPERATION, f"action {name!r}: this server is read-only")
        if key == "heartbeat":
            return self._call(a.heartbeat, "Heartbeat")
        if key == "status":
            st = self._call(lambda: a.status(max_age=0), "Status")
            return json.dumps(st.as_dict())
        if key == "faults":
            return json.dumps(self._call(a.faults, "Faults"))
        if key == "clearfaults":
            text = parameters.strip()
            note = f"ClientID {client}: {text or 'no reason given'}"
            auto = text.startswith(AUTO_CLEAR_PREFIX)
            return self._call(lambda: a.clear_faults(note, auto=auto), "ClearFaults")
        if key in ("getfaults", "geterrors"):
            command = "GET_FAULTS" if key == "getfaults" else "GET_ERRORS"
            return self._call(lambda: a.pac.command(command), name)
        raise AlpacaException(ACTION_NOT_IMPLEMENTED, f"action {name!r} is not supported")

    def _device_state(self) -> list[dict[str, Any]]:
        state: list[dict[str, Any]] = [
            {"Name": "AtHome", "Value": False},
            {"Name": "AtPark", "Value": False},
        ]
        try:
            shutter = self._call(self.aqawan.shutter_status, "ShutterStatus")
            state.append({"Name": "ShutterStatus", "Value": shutter})
            state.append({"Name": "Slewing", "Value": shutter in (OPENING, CLOSING)})
        except AlpacaException as exc:
            log.warning("DeviceState without ShutterStatus: %s", exc)
        stamp = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")
        state.append({"Name": "TimeStamp", "Value": stamp})
        return state

    # -- lifecycle --------------------------------------------------------------------

    def start(self) -> AqawanServer:
        if self.config.routine_clear:
            # The device server's own loop, as legacy domeControl.py: it
            # runs whatever the supervisor does (or whether it runs at all).
            self._loop.call_soon_threadsafe(self.aqawan._spawn, self.aqawan.routine_clear_loop())
        self._http_thread = threading.Thread(
            target=self.serve_forever, name="aqawan-http", daemon=True
        )
        self._http_thread.start()
        if self.config.discovery_port is not None:
            host = self.server_address[0]
            self._discovery = _Discovery(host, self.config.discovery_port, self.server_address[1])
            self._discovery.start()
        return self

    def stop(self) -> None:
        if self._discovery is not None:
            self._discovery.stop()
        self.shutdown()
        self.server_close()
        if self._http_thread is not None:
            self._http_thread.join(timeout=5)
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(self.aqawan.shutdown(), self._loop).result(5)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._loop_thread.join(timeout=5)


class _Discovery:
    """Alpaca UDP discovery: answer ``alpacadiscovery1`` with our HTTP port."""

    def __init__(self, host: str, port: int, http_port: int) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.reply = json.dumps({"AlpacaPort": http_port}).encode()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="aqawan-discovery", daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data, peer = self.sock.recvfrom(1024)
            except TimeoutError:
                continue
            except OSError:
                return
            if data.startswith(b"alpacadiscovery1"):
                with contextlib.suppress(OSError):
                    self.sock.sendto(self.reply, peer)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self.sock.close()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", required=True, help="JSON config file (see module doc)")
    ap.add_argument(
        "--hardware",
        action="store_true",
        help="allow a real PAC (the config must also say allow_hardware)",
    )
    ap.add_argument("--listen", help="host:port, overriding the config")
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    config = load_device_config(args.config, AqawanConfig.from_dict)
    if args.listen:
        config.listen = args.listen
    try:
        server = AqawanServer(config, hardware=args.hardware)
    except HardwareNotAllowed as exc:
        log.error("%s", exc)
        sys.exit(2)
    server.start()
    print(
        json.dumps(
            {"url": f"http://{server.address}", "pac": f"{server.pac_ip}:{config.pac.port}"}
        ),
        flush=True,
    )
    stop = threading.Event()
    import signal

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    server.stop()


if __name__ == "__main__":
    main()
