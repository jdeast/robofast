"""The recovery ladder: what the sequencer tries when a device fails, before
the telescope escalates and sits out (docs/recovery.md; a telescope that
sits out is checked again at the next observation and rejoins when its
check passes: robofast/sequencer.py, "Sitting out").

Legacy MINERVA had ``recover()``, ``killPWI``/``restartPWI`` and
``powercycle`` in ``cdk700.py``, called ad hoc. Here each device of a
telescope (``telescope``, ``camera``, ``focuser``, ``rotator``,
``filterwheel``, ``guider``) may have a :class:`DevicePolicy` listing the
rungs to climb, in order:

1. ``reconnect`` -- drop the device's Alpaca client and connect afresh;
2. ``restart`` -- restart the vendor software through a configured hook
   (a command, e.g. a service restart on the telescope's Windows PC over
   ssh, or an HTTP request; it must exit 0 once the software answers
   again), then reconnect;
3. ``reenable`` (telescope only, opt-in) -- with PWI connected and an axis
   disabled or reporting a drive error: ``AbortSlew``, the mount held
   still, ``MotorsDisable``, ``MountDisconnect``, ``MountConnect``,
   ``MotorsEnable`` with retries, each followed by its fixed wait: a drive
   that lost its commutation commutates again without a power cycle
   (MINERVA T2 and T3, 2026-12-07);
4. ``home`` (telescope only) -- if robofast's PWI server
   (:mod:`robofast.devices.pwi_server`) reports the mount not homed: its
   Alpaca ``FindHome`` (unparking first and parking again after if it was
   parked), wait until it stops, bounded by ``home_timeout``. A server
   that does not allow homing (``allow_find_home`` false: NotImplemented),
   or a telescope that is not a PWI server, **skips** the rung (logged as
   unavailable, never counted as a recovery). An axis lost during the
   home is enabled again, once, and the home sent again;
5. ``powercycle`` -- power-cycle the device's PDU outlet through the PDU's
   Alpaca Switch server (:mod:`robofast.devices.pdu_server`:
   ``Action("PowerOff")``, ``off_time`` s, ``Action("PowerOn")``; or with
   ``off_time`` null its own reboot, ``Action("PowerCycle")``), wait for it
   to boot, reconnect. A camera that
   shares its power and USB with the mount (MINERVA's "black box": legacy
   ``imager.recover()`` shut the telescope down and killed PWI before
   power-cycling a camera, and started PWI and initialized the mount
   after) says so: ``powercycle.requires_pwi_stop`` with ``pwi_stop`` and
   ``pwi_start`` hooks (as ``restart``). The rung then stops PWI, cycles,
   starts PWI (also when the cycle failed), and brings the mount back
   (reconnect, ``MountConnect``/``MotorsEnable``, ``home`` if the server
   allows it). It needs ``requires_parked``.
   The **telescope's own** outlet (MINERVA's ``panel``: the mount
   controller) cuts the mount: the controller comes back disconnected,
   disabled and with its encoders lost. The telescope's ``powercycle`` rung
   therefore (after ``pwi_start``, with ``requires_pwi_stop``: legacy
   stopped PWI before cycling the panel and started it after) reconnects,
   reconnects PWI to the mount (``MountConnect``, ``MotorsEnable``) and
   **homes** it, and on a PWI server counts only once the mount is homed:
   powercycle, then home, whatever the order of ``steps``. A server that
   may not home (``allow_find_home`` false) fails the rung.

The ``guider`` is a device too (the guider service of
:mod:`robofast.guider.service` and its camera, the FAU camera on MINERVA):
any guider failure (``GuiderError``: an acquisition that times out, a
camera that stops answering) climbs its ladder, as for any other device.
``reconnect`` asks the service to close and open its camera again
(``POST /reconnect``); ``restart`` is the hook that restarts the camera's
driver (e.g. the ASCOM Remote server of an Alpaca guide camera) or the
guider service itself; ``powercycle`` the guide camera's outlet (often
with ``requires_pwi_stop``). Its check is the service's ``GET /status``,
answering and not ``failed``.

Every reconnection runs the device owner's ``on_connect`` hook: a cooled
camera's cooler is set again there (robofast/cooling.py; MINERVA T1's
Andor driver switches it off on a reconnect). A camera's **cooling fault**
(its cooler on, the CCD not at its setpoint after the settle time:
:class:`~robofast.cooling.CoolingFault`) climbs the camera's ladder too;
there each rung also sets the cooler again and must see the CCD reach its
setpoint (``recover``'s ``check``) before it counts as a recovery, and an
exhausted ladder disables the camera for the night rather than giving up
on the telescope (robofast/sequencer.py, docs/cooling.md).

On a telescope served by robofast's PWI server (it answers
``Action("Status")``), ``reconnect`` and ``restart`` also bring the mount
up, as legacy ``cdk700.initialize()``: ``Action("MountConnect")`` if PWI
says it is not connected, ``connect_settle`` s, then if either axis is
disabled ``Action("MotorsEnable")`` (after the PWI server's ``setmodel``
is done), ``enable_settle`` s, and while an axis is still disabled or
reports a drive error ``MotorsDisable``, ``enable_retry_delay`` s and
``MotorsEnable`` again, at most ``enable_attempts`` times. These waits are
fixed and slept in full (PWI2 gives no feedback on a controller still
booting or a drive still commutating; JDE 2026-12-07); ``Status`` is read
after each only to confirm (after ``MountConnect``, polled for at most
``mount_connect_timeout`` s more). Their defaults are legacy's
(docs/recovery.md, "The mount's waits").

After each rung the device must answer (``verify``: a read of a member,
within ``verify_timeout``) or the next rung is tried. A PWI telescope must
also be usable: ``Status`` shows it connected with both axes enabled,
if its steps include ``home``, homed (a mount that answers but is not homed
fails the rung at once, so ``home`` comes next), and no ``clock_error``
(PWI's own clock wrong, its RA/Dec slews refused: MINERVA T1 2026-12-15;
``reconnect`` cannot fix it, the ``restart`` rung's PWI restart does). Every rung is bounded
(``step_timeout``; ``home``: ``home_timeout``) and alarmed (the sequencer's
:meth:`alarm`). A rung that
worked has only **provisionally** fixed the device: it reported itself
working, it has not yet proven it (JDE 2026-12-26; MINERVA T4 n20261224/25:
``reconnect`` read a healthy status, the slew fault came back, and the
restart rung never ran). The device proves itself by completing its next
science step (the sequencer calls :meth:`RecoveryLadder.proven`: a slew to a
science target for the telescope, an observation that ended well for
every device); only that resets its ladder. Until then a repeat fault starts
one rung above the last that worked, and once every rung has run since the
device last proved itself, a repeat fault exhausts the ladder at once (its
:attr:`RecoveryResult.tried` is the climb since then): escalate. The
ladder is also **exhausted** when every rung from where this climb started
failed or was refused by its guards (the power-cycle guards are the brake
on a device that keeps failing). Two exceptions keep the time-based rule
(a quiet ``escalate_window`` resets the ladder; a repeat after the top
rung runs the top rung again): the guider (clouds look like a guider that
stops guiding, and nothing proves it under them; fault nights, I16) and a
climb asked for with ``again=True`` (the sequencer's rechecks of a
telescope already escalated: sitting out, or unparked while waiting for a
lease). What an
exhausted ladder means for the telescope is the sequencer's
(docs/recovery.md, "When recovery fails").

Power cycling is guarded: only outlets the policy names (and the PDU
server marks ``cycle``: never the enclosure controller, the weather
station, the network or anything else the safety path needs), at most
``max_powercycles`` a night (null: no nightly cap), once per
``min_interval`` s between ladder climbs, and no more once
``max_failed_powercycles`` cycles in a row have not brought the device back
(a cycle that does resets the count; JDE 2026-12-05) -- all counted over
the whole night, every sequencer run of it: the evening calibrations, the
night, its restarts and the morning calibrations; robofast/night_state.py;
MINERVA dry run 2026-11-29. One ``powercycle`` rung may cycle up to
``powercycle_attempts`` times in a row (boot, verify each) while the device
does not come back, every guard checked before each attempt. Cycling is
only with
the telescope parked (``requires_parked``; the telescope's own outlet also
when PWI is connected and reports an axis disabled -- a drive fault, which
the cycle clears -- and the mount, stopped, holds still: ``fault_still_time``,
``fault_still_deg``; MINERVA T3 2026-11-26; or when PWI answers but cannot
connect to the mount's controller even after ``MountConnect``: MINERVA T4
2026-11-26) and the camera idle and, if
``camera_warm_above`` is set, warmer than that (so a cooled CCD is never
cut off cold) -- each check skipped only for the device being cycled
itself when it cannot answer, with one exception: a camera that cannot
answer (one disabled for the night, say) is not exposing, so it counts as
idle for another device's cycle (``recovery_cycle_camera_silent``; MINERVA
T2 2026-11-29). ``camera_warm_above`` still refuses another device's cycle
when the camera's temperature is unknown.

An exhausted ladder is **escalated** (robofast/escalation.py): an agent
hook, if configured, gets the incident to try a fix, and a person always
gets one summary of it. ``escalate`` in a telescope's ``recovery`` entry
applies to every device; a device's own ``escalate`` is merged over it.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from robofast.cancel import isolated
from robofast.escalation import EscalationPolicy
from robofast.owner import GrantRevoked

log = logging.getLogger(__name__)

__all__ = [
    "RUNGS",
    "DevicePolicy",
    "MountAccess",
    "PDUSwitch",
    "RecoveryLadder",
    "RecoveryResult",
    "is_guider_error",
]

RUNGS = ("reconnect", "restart", "reenable", "home", "powercycle")
#: Rungs only a telescope has.
TELESCOPE_RUNGS = ("reenable", "home")
#: ASCOM NotImplemented and ActionNotImplemented: the device cannot do it.
NOT_IMPLEMENTED = (0x400, 0x40C)
#: robofast's PDU server's power-cycle action (``powercycle.action``).
POWERCYCLE_ACTION = "PowerCycle"
#: robofast's PDU server's two-step cycle (``powercycle.off_time``).
POWER_OFF_ACTION, POWER_ON_ACTION = "PowerOff", "PowerOn"
#: Legacy MINERVA's waits (minerva-control, minerva_library/cdk700.py at
#: 08b3811), the defaults of the ladder's own: the panel off 60 s (line
#: 2106); PWI started, then 10 s (startPWI, 2166); after ``mount connect``
#: 10 s (initialize, 227); after ``mount enable`` 5.25 s (initialize, 234);
#: an enable that did not take sent again after 5 s (mountEnableMotors, 841).
LEGACY_OFF_TIME = 60.0
LEGACY_PWI_START_SETTLE = 10.0
#: At most this long (s) after the connect settle, wait for the PWI server's
#: ``setmodel`` (``model_busy`` in its Status) before ``MotorsEnable``.
MODEL_WAIT = 60.0
DEVICES = ("telescope", "camera", "focuser", "rotator", "filterwheel", "guider")
#: The member read to check a device answers.
VERIFY = {
    "telescope": "AtPark",
    "camera": "CameraState",
    "focuser": "Position",
    "rotator": "Position",
    "filterwheel": "Position",
    # The guider service's GET /status (the sequencer's probe for it).
    "guider": "status",
}


@dataclass
class DevicePolicy:
    """One device's rungs and their settings (module doc)."""

    steps: list[str] = field(default_factory=lambda: ["reconnect"])
    #: ``{"command": [...]}`` (run, must exit 0) or ``{"url": ..., "method":
    #: "POST"}``; ``settle`` s after it.
    restart: dict[str, Any] | None = None
    #: ``{"pdu": "host:port", "switch": id, "boot_time": s, "action":
    #: name}`` (the PDU's Alpaca Switch server, the switch id of this
    #: device's outlet, and the server's power-cycle action: default
    #: ``"PowerCycle"``, robofast's PDU server's). ``"requires_pwi_stop":
    #: true`` with ``"pwi_stop"`` and ``"pwi_start"`` hooks (as ``restart``):
    #: the device shares power/USB with the mount, or (the telescope's
    #: policy) is the mount, so PWI is stopped before the cycle and started
    #: after (module doc).
    powercycle: dict[str, Any] | None = None
    step_timeout: float = 180.0
    verify_timeout: float = 60.0
    escalate_window: float = 3600.0
    requires_parked: bool = True
    requires_camera_idle: bool = True
    camera_warm_above: float | None = None
    #: Between power cycles of the device (s): between two ladder climbs,
    #: not between the attempts of one ``powercycle`` rung.
    min_interval: float = 1800.0
    #: Power cycles of the device a night (None: no nightly cap).
    max_powercycles: int | None = 1
    #: Power cycles in a row that did not bring the device back (the rung's
    #: verify failed) after which the rung refuses for the rest of the night
    #: (None: no such limit). A cycle that brings it back resets the count.
    max_failed_powercycles: int | None = None
    #: Power cycles one ``powercycle`` rung may try, one after another
    #: (``boot_time`` and verify each), while the device does not come back.
    powercycle_attempts: int = 1
    #: The ``home`` rung's bound (s): a CDK700 homes in 33-58 s, but azimuth
    #: may first travel ~100 deg to its NoWrap sensor (docs/pwi.md).
    home_timeout: float = 300.0
    #: After ``MountConnect``: how long (s) to wait for PWI to report the
    #: mount connected, and after ``MotorsEnable`` for both axes enabled.
    #: PWI answers the command at once and connects later: a mount controller
    #: still booting after its panel power cycle (MINERVA T3/T4 2026-11-26,
    #: T2 2026-11-25) was not connected 5 s after it, and was a few minutes
    #: later.
    mount_connect_timeout: float = 120.0
    #: The telescope's own power cycle with the mount not parked (module
    #: doc): the mount must not move by more than ``fault_still_deg`` on
    #: either axis in ``fault_still_time`` s.
    fault_still_time: float = 5.0
    fault_still_deg: float = 0.05
    #: The mount's fixed waits (s), slept in full whatever PWI reports (PWI2
    #: gives no feedback on a controller that is still booting or
    #: commutating; JDE 2026-12-07). Status is read only after each, to
    #: confirm. Defaults are legacy's (``LEGACY_*`` above; cdk700.py lines):
    #: after ``MountConnect`` (227).
    connect_settle: float = 10.0
    #: After ``MotorsEnable`` (234).
    enable_settle: float = 5.25
    #: Between an enable that did not take (an axis still disabled, or
    #: reporting a drive error) and the next: ``MotorsDisable``, this wait,
    #: ``MotorsEnable`` again (841).
    enable_retry_delay: float = 5.0
    #: ``MotorsEnable`` sent at most this many times in a row (legacy: 2 per
    #: initialize, and initialize again on every rung).
    enable_attempts: int = 3
    #: The ``reenable`` rung: after ``MotorsDisable`` and after
    #: ``MountDisconnect`` (JDE's hand recovery of T2, 2026-12-07; legacy's
    #: shutdown() sent both without a wait, 2096-2098).
    disable_settle: float = 5.0
    disconnect_settle: float = 5.0
    #: The last step: the agent hook and its limits (robofast/escalation.py).
    escalate: dict[str, Any] | bool | None = None

    def __post_init__(self) -> None:
        self.escalation = EscalationPolicy.from_dict(_escalate_entry(self.escalate))
        always = ("powercycle_attempts", "enable_attempts")
        for key in ("max_powercycles", "max_failed_powercycles", *always):
            v = getattr(self, key)
            if v is None and key not in always:
                continue
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                none = "" if key in always else " or null"
                raise ValueError(f"recovery.{key}: an integer >= 1{none}, not {v!r}")
        for key in (
            "connect_settle",
            "enable_settle",
            "enable_retry_delay",
            "disable_settle",
            "disconnect_settle",
        ):
            v = getattr(self, key)
            if isinstance(v, bool) or not isinstance(v, int | float) or v < 0:
                raise ValueError(f"recovery.{key}: seconds >= 0, not {v!r}")
        bad = [s for s in self.steps if s not in RUNGS]
        if bad:
            raise ValueError(f"recovery steps {bad}: expected some of {RUNGS}")
        if "restart" in self.steps and not self.restart:
            raise ValueError("recovery: a restart step needs a restart hook")
        if self.restart and not (self.restart.get("command") or self.restart.get("url")):
            raise ValueError("recovery.restart: a command or a url")
        if "powercycle" in self.steps:
            pc = self.powercycle or {}
            if not pc.get("pdu") or pc.get("switch") is None:
                raise ValueError("recovery: a powercycle step needs powercycle.pdu and .switch")
        if self.powercycle is not None:
            action = self.powercycle.get("action", POWERCYCLE_ACTION)
            if not isinstance(action, str) or not action:
                raise ValueError("recovery.powercycle.action: an Alpaca action name")
            off = self.powercycle.get("off_time", LEGACY_OFF_TIME)
            if off is not None and (
                isinstance(off, bool) or not isinstance(off, int | float) or off <= 0
            ):
                raise ValueError(
                    "recovery.powercycle.off_time: seconds > 0, or null (the PDU's own reboot)"
                )
            if self.powercycle.get("requires_pwi_stop"):
                for key in ("pwi_stop", "pwi_start"):
                    hook = self.powercycle.get(key)
                    if not isinstance(hook, dict) or not (hook.get("command") or hook.get("url")):
                        raise ValueError(
                            f"recovery.powercycle.requires_pwi_stop: needs a {key} hook"
                            " (a command or a url)"
                        )
                if not self.requires_parked:
                    raise ValueError(
                        "recovery.powercycle.requires_pwi_stop: needs requires_parked"
                        " (the telescope is shut down for the cycle)"
                    )

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> DevicePolicy:
        d = {k: v for k, v in dict(d).items() if not k.startswith("_")}
        known = set(cls.__dataclass_fields__)
        if set(d) - known:
            raise ValueError(f"recovery: unknown keys {sorted(set(d) - known)}")
        return cls(**d)


@dataclass
class MountAccess:
    """The telescope, for a rung of another device that restarts PWI
    (``powercycle.requires_pwi_stop``): as :meth:`RecoveryLadder.recover`'s
    ``reconnect``, ``probe`` and ``call``."""

    reconnect: Callable[[], Any]
    probe: Callable[[str], Awaitable[Any]]
    call: Callable[..., Awaitable[Any]]


def is_guider_error(error: str) -> bool:
    """A guider's failure, from the sequencer's error text (a
    ``GuiderError``'s repr or message)."""
    return "GuiderError" in error or error.startswith("guider ")


async def _reconnect(reconnect: Callable[[], Any]) -> None:
    """``reconnect()``, awaited if it returns an awaitable."""
    r = reconnect()
    if inspect.isawaitable(r):
        await r


def _escalate_entry(e: Any) -> dict[str, Any]:
    """An ``escalate`` entry as a mapping: ``false`` is ``{"agent": false}``
    (straight from the exhausted ladder to the person)."""
    if e is None:
        return {}
    if e is False:
        return {"agent": False}
    if not isinstance(e, dict):
        raise ValueError("recovery.escalate: a mapping, or false")
    return dict(e)


class Skipped(Exception):
    """A rung that cannot be done here (logged; not a recovery)."""


class NotUsable(Exception):
    """The device answers but cannot observe (not connected, an axis
    disabled, not homed): no point waiting for it."""


def _not_implemented(exc: BaseException) -> bool:
    return getattr(exc, "number", None) in NOT_IMPLEMENTED


def _axes_off(pwi: dict[str, Any]) -> list[str]:
    """The axes a PWI server's Status ``pwi`` entry reports disabled."""
    return [a for a in ("az", "alt") if pwi.get(f"{a}_enabled") is False]


def _axis_errors(pwi: dict[str, Any]) -> list[str]:
    """The drive errors it reports (PWI2's motor error codes, non-zero)."""
    out = []
    for axis in ("az", "alt"):
        err = pwi.get(f"{axis}_motor_error")
        if isinstance(err, list | tuple) and len(err) == 2 and err[0]:
            out.append(f"{axis} drive error {err[0]}: {err[1]}")
    return out


@dataclass
class RecoveryResult:
    device: str
    #: The rungs tried and how each went.
    tried: list[tuple[str, str]]
    recovered: bool
    #: Every rung from where this climb started failed, or every rung has
    #: run since the device last proved itself: escalate (the telescope then
    #: sits out: robofast/sequencer.py).
    exhausted: bool
    #: Exhausted because the device failed again before proving itself
    #: after every rung (module doc): a device that answers but does not
    #: work, so (as the same error three times) only a retry or a readmit
    #: lets the telescope back in.
    unproven: bool = False


class PDUSwitch:
    """The PDU's Alpaca Switch server (robofast.devices.pdu_server)."""

    def __init__(self, address: str, timeout: float = 15.0) -> None:
        self.address = address
        self.timeout = timeout

    async def cycle(self, switch: int, action: str = POWERCYCLE_ACTION) -> None:
        """The PDU's own reboot of the outlet (off, its delay, on)."""
        await self._action(action, switch)

    async def off(self, switch: int) -> None:
        """Switch a cycle outlet off (the first half of a cycle: the PDU
        server's guards apply, and it switches it on itself if no
        :meth:`on` follows in its ``max_off_time``)."""
        await self._action(POWER_OFF_ACTION, switch)

    async def on(self, switch: int) -> None:
        await self._action(POWER_ON_ACTION, switch)

    async def _action(self, action: str, switch: int) -> None:
        from robofast.alpaca_client import AlpacaDevice

        dev = AlpacaDevice(self.address, "switch", 0)
        try:
            await dev.connect(timeout=self.timeout)
            await dev.call("Action", action, str(int(switch)), timeout=self.timeout)
        finally:
            await dev.aclose()


async def run_hook(hook: dict[str, Any], timeout: float) -> str:
    """Run a restart hook (module doc); raise on failure."""
    if hook.get("command"):
        cmd = [str(c) for c in hook["command"]]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"restart hook {cmd[0]} timed out after {timeout} s") from None
        text = out.decode("utf-8", "replace").strip()[-300:]
        if proc.returncode != 0:
            raise RuntimeError(f"restart hook {cmd[0]} exited {proc.returncode}: {text}")
        return text
    import httpx

    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await isolated(client.request(hook.get("method", "POST"), hook["url"]))
        r.raise_for_status()
        return r.text[-300:]


class RecoveryLadder:
    """One telescope's recovery policies (module doc).

    ``policies`` by device kind. ``alarm(text)`` and ``event(what, **kw)``
    report; ``pdu`` makes a :class:`PDUSwitch`-like object from an address
    (tests pass fakes); ``hook`` runs a restart hook."""

    def __init__(
        self,
        telescope: str,
        policies: dict[str, DevicePolicy],
        *,
        alarm: Callable[[str], None] | None = None,
        event: Callable[..., None] | None = None,
        pdu: Callable[[str], Any] = PDUSwitch,
        hook: Callable[[dict[str, Any], float], Awaitable[str]] = run_hook,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        bad = set(policies) - set(DEVICES)
        if bad:
            raise ValueError(f"recovery: unknown devices {sorted(bad)}")
        for kind, pol in policies.items():
            only = [s for s in pol.steps if s in TELESCOPE_RUNGS]
            if only and kind != "telescope":
                raise ValueError(f"recovery.{kind}: {only} is a telescope step")
        self.telescope = telescope
        self.policies = policies
        self.alarm = alarm or (lambda text: None)
        self.event = event or (lambda what, **kw: None)
        self.pdu = pdu
        self.hook = hook
        # time.monotonic read at each call, not bound here (virtual time
        # patches it: robofast/testing/virtual_time.py).
        self.clock = clock or (lambda: time.monotonic())
        self.sleep = sleep
        #: Next rung per device (clamped to the top rung), when it last
        #: failed, power cycles tonight.
        self.level: dict[str, int] = {}
        self.last_failure: dict[str, float] = {}
        self.cycles: dict[str, list[float]] = {}
        #: Power cycles in a row per device that did not bring it back
        #: (``max_failed_powercycles``).
        self.failed_cycles: dict[str, int] = {}
        #: Per device: did the current powercycle attempt's PDU cycle happen.
        self._cycled: dict[str, bool] = {}
        self.history: list[RecoveryResult] = []
        #: Per device: the rungs tried since it last proved itself (module
        #: doc), for the escalation when a repeat fault finds none left.
        self.climb: dict[str, list[tuple[str, str]]] = {}
        #: Devices whose ladder the config skips on purpose (a ``_``-prefixed
        #: entry named after the device, e.g. ``_camera_skipped_dead_cooler``)
        #: -> that entry's key: reported as skipped, not as missing.
        self.skipped: dict[str, str] = {}
        #: Called with the device kind as each power cycle is counted (before
        #: the PDU is asked): the sequencer keeps the night's count in its
        #: night state file (robofast/night_state.py), so the next run of
        #: the night (the morning calibrations, a restart) honours it.
        self.on_cycle: Callable[[str], None] | None = None
        #: Called with the device kind and its count of power cycles in a row
        #: that did not bring it back, whenever that count changes (kept in
        #: the night state file as the cycles are).
        self.on_failed_cycles: Callable[[str, int], None] | None = None

    @classmethod
    def from_config(cls, telescope: str, d: dict[str, Any], **kw: Any) -> RecoveryLadder:
        raw = dict(d)
        d = {k: v for k, v in raw.items() if not k.startswith("_")}
        # A device's ladder commented out ("_camera_skipped_dead_cooler":
        # MINERVA T4's dead cooler): skipped on purpose, not missing.
        skipped = {
            kind: k
            for k in raw
            if k.startswith("_")
            for kind in DEVICES
            if k[1:].startswith(kind) and kind not in d
        }
        top = _escalate_entry(d.pop("escalate", None))
        policies = {}
        for k, v in d.items():
            v = dict(v)
            own = _escalate_entry(v.get("escalate"))
            if top or own:
                v["escalate"] = {**top, **own}
            policies[k] = DevicePolicy.from_dict(v)
        ladder = cls(telescope, policies, **kw)
        ladder.skipped = skipped
        return ladder

    def escalation(self, kind: str) -> EscalationPolicy:
        """``kind``'s escalation policy (module doc)."""
        return self.policies[kind].escalation

    def reset(self, kind: str) -> None:
        """Start ``kind``'s ladder from its first rung again."""
        self.level.pop(kind, None)
        self.last_failure.pop(kind, None)
        self.climb.pop(kind, None)

    def proven(self, kind: str | None = None) -> list[str]:
        """``kind`` (None: every device) completed a science step: whatever
        rung last brought it back held (module doc), so its ladder starts
        from the first rung again. Returns the devices whose ladder was
        reset (those with a climb pending)."""
        kinds = list(self.policies) if kind is None else [kind]
        done = [k for k in kinds if self.level.get(k, 0) > 0]
        for k in done:
            tried = self.climb.get(k, [])
            self.reset(k)
            self.event("recovery_proven", device=k, tried=[f"{r}: {o}" for r, o in tried])
            log.info("%s %s: proven by a science step; ladder reset", self.telescope, k)
        return done

    def restore_cycles(self, kind: str, ages: list[float]) -> None:
        """Tonight's earlier power cycles of ``kind``, ``ages`` s ago (an
        earlier run of the night: robofast/night_state.py): they count
        towards ``max_powercycles`` and ``min_interval`` as this run's own."""
        now = self.clock()
        self.cycles[kind] = sorted(now - max(0.0, float(a)) for a in ages)

    def restore_failed_cycles(self, kind: str, n: int) -> None:
        """Tonight's count of power cycles in a row of ``kind`` that did not
        bring it back (an earlier run of the night): towards
        ``max_failed_powercycles``."""
        self.failed_cycles[kind] = max(0, int(n))

    def _set_failed_cycles(self, kind: str, n: int) -> None:
        if self.failed_cycles.get(kind, 0) == n:
            return
        self.failed_cycles[kind] = n
        if self.on_failed_cycles is not None:
            try:
                self.on_failed_cycles(kind, n)
            except Exception:  # keeping the count must not stop the rung
                log.exception("%s %s: recording the failed power cycles", self.telescope, kind)

    async def verify(self, kind: str, *, reconnect, probe, call=None) -> None:
        """Check ``kind`` answers and (a PWI telescope) is usable, as after a
        rung, bounded by its ``verify_timeout``; raise if not."""
        pol = self.policies[kind]
        async with asyncio.timeout(pol.verify_timeout + 10):
            await self._verify(kind, pol, reconnect, probe, call)

    async def mount_fault(self, probe, call) -> str | None:
        """Why a PWI telescope is not usable now (its server's ``Status``:
        PWI not connected to the mount, an axis disabled, PWI's clock
        wrong), or None (usable, or not a PWI server). One read, no
        reconnect: for a check outside the ladder (the sequencer's, after
        an operator's manual control ends)."""
        try:
            await self._usable(probe, call, need_homed=False)
        except NotUsable as exc:
            return str(exc)
        return None

    def device_for(self, error: str, names: dict[str, str]) -> str | None:
        """Which device an error came from: ``names`` maps device kind to
        its owner name (DeviceError messages start with it). A guider's
        error (``GuiderError``; robofast.guider.service.GuiderRemote's
        messages start with ``guider``) is the ``guider``'s."""
        for kind, name in names.items():
            if kind in self.policies and f"{name}." in error:
                return kind
        if "guider" in self.policies and is_guider_error(error):
            return "guider"
        return None

    async def recover(
        self,
        kind: str,
        *,
        reconnect: Callable[[], None],
        probe: Callable[[str], Awaitable[Any]],
        others: Callable[[str, str], Awaitable[Any]] | None = None,
        call: Callable[..., Awaitable[Any]] | None = None,
        mount: MountAccess | None = None,
        check: Callable[[], Awaitable[Any]] | None = None,
        check_time: float = 0.0,
        again: bool = False,
    ) -> RecoveryResult:
        """Climb ``kind``'s ladder (module doc). ``reconnect()`` drops its
        client (it may return an awaitable: the guider's asks its service);
        ``probe(member)`` reads one of its members; ``others(device,
        member)`` reads another device of the telescope (for the power-cycle
        preconditions); ``call(member, *args)`` calls one of its methods
        (a telescope's PWI actions and ``FindHome``; None: none). ``mount``
        reaches the telescope itself, to bring it back after a power cycle
        with ``requires_pwi_stop``. ``check()``, if given, runs after each
        rung's verify and must pass too (a camera's cooling fault: the CCD
        back at its setpoint, robofast/cooling.py), bounded by a further
        ``check_time`` s. ``again``: a recheck of a device already
        escalated (module doc): past the top rung it runs the top rung
        again instead of escalating once more."""
        pol = self.policies[kind]
        now = self.clock()
        timed = again or kind == "guider"
        if timed and now - self.last_failure.get(kind, -1e18) > pol.escalate_window:
            self.level[kind] = 0
            self.climb.pop(kind, None)
        self.last_failure[kind] = now
        who = f"{self.telescope} {kind}"
        level = self.level.get(kind, 0)
        if level >= len(pol.steps) and not timed:
            # Every rung has run since the device last proved itself, and it
            # failed again: none held (module doc; JDE 2026-12-26).
            tried = list(self.climb.get(kind, []))
            res = RecoveryResult(kind, tried, False, True, unproven=True)
            self.history.append(res)
            self.event("recovery_unproven", device=kind, tried=[f"{r}: {o}" for r, o in tried])
            self.alarm(
                f"{who}: failed again before proving itself after every rung "
                f"({', '.join(pol.steps)}): escalating"
            )
            return res
        # The guider and a recheck (``timed``): never past the top rung, a
        # repeat after the top rung worked runs it again, its own guards
        # (min_interval, max_powercycles, max_failed_powercycles) the brake
        # (MINERVA T4 2026-12-18, the guiders 2026-12-17: a fault soon after
        # a power cycle that worked was "exhausted" with no rung tried).
        start = min(level, len(pol.steps) - 1)
        tried: list[tuple[str, str]] = []
        climb = self.climb.setdefault(kind, [])
        for i in range(start, len(pol.steps)):
            rung = pol.steps[i]
            self.level[kind] = i + 1
            bound = self._bound(rung, kind, pol)
            try:
                if rung == "powercycle":
                    await self._powercycles(
                        kind,
                        pol,
                        bound + pol.verify_timeout + check_time,
                        reconnect,
                        probe,
                        others,
                        call,
                        mount,
                        check,
                    )
                else:
                    async with asyncio.timeout(bound + pol.verify_timeout + check_time):
                        await self._rung(rung, kind, pol, reconnect, probe, others, call, mount)
                        await self._verify(kind, pol, reconnect, probe, call)
                        if check is not None:
                            await check()
            except Skipped as exc:
                why = str(exc)
                tried.append((rung, f"skipped: {why}"))
                climb.append(tried[-1])
                log.warning("%s: recovery %s skipped: %s", who, rung, why)
                self.event("recovery_step", device=kind, step=rung, ok=False, skipped=why[:200])
                self.alarm(f"{who}: recovery {rung} unavailable: {why[:120]}")
                continue
            except Exception as exc:
                why = str(exc) or type(exc).__name__
                tried.append((rung, f"failed: {why}"))
                climb.append(tried[-1])
                self.event("recovery_step", device=kind, step=rung, ok=False, error=why[:200])
                self.alarm(f"{who}: recovery {rung} failed: {why[:120]}")
                continue
            tried.append((rung, "ok"))
            climb.append(tried[-1])
            self.event("recovery_step", device=kind, step=rung, ok=True)
            self.alarm(f"{who}: recovered by {rung}")
            res = RecoveryResult(kind, tried, True, False)
            self.history.append(res)
            return res
        res = RecoveryResult(kind, tried, False, True)
        self.history.append(res)
        self.alarm(f"{who}: recovery ladder exhausted ({', '.join(pol.steps)}): escalating")
        return res

    @staticmethod
    def _enable_budget(pol: DevicePolicy) -> float:
        """The longest bringing the mount up may take (:meth:`_mount_up`):
        MountConnect, its settle, the model wait and every enable attempt,
        with 10 s per command or read."""
        n = pol.enable_attempts
        return (
            pol.mount_connect_timeout
            + pol.connect_settle
            + MODEL_WAIT
            + n * (pol.enable_settle + 10.0)
            + (n - 1) * (pol.enable_retry_delay + 10.0)
        )

    def _bound(self, rung: str, kind: str, pol: DevicePolicy) -> float:
        """A rung's bound (s), its verify and check aside."""
        bound = pol.step_timeout
        if kind == "telescope":
            up = self._enable_budget(pol)
            if rung in ("reconnect", "restart"):
                bound += up
            elif rung == "reenable":
                bound += up + pol.disable_settle + pol.disconnect_settle + pol.fault_still_time
            elif rung == "home":
                # Bring the mount up, home; an axis lost during it: again.
                bound = 2 * (pol.home_timeout + up)
            elif rung == "powercycle":
                # The cycle, its boot, the mount up and homed (module doc).
                bound += 2 * (pol.home_timeout + up)
        if rung == "powercycle":
            pc = pol.powercycle or {}
            bound += float(pc.get("off_time", LEGACY_OFF_TIME) or 0.0)
            bound += float(pc.get("boot_time", 60.0))
        return bound

    async def _verify(
        self, kind: str, pol: DevicePolicy, reconnect, probe, call=None, *, homed: bool = False
    ) -> None:
        """``homed``: a PWI telescope must be homed even when its steps do
        not include ``home`` (after its own power cycle)."""
        deadline = self.clock() + pol.verify_timeout
        last: Exception | None = None
        while True:
            try:
                value = await probe(VERIFY[kind])
                if kind == "guider" and isinstance(value, dict) and value.get("state") == "failed":
                    raise RuntimeError(f"the guider is failed: {value.get('reason')}")
                if kind == "telescope":
                    await self._usable(probe, call, need_homed=homed or "home" in pol.steps)
                return
            except NotUsable:
                raise
            except Exception as exc:
                last = exc
                if kind != "guider":  # its reconnect is a rung, not a cheap client drop
                    await _reconnect(reconnect)
            if self.clock() >= deadline:
                raise RuntimeError(f"still not answering: {last}")
            await self.sleep(min(2.0, pol.verify_timeout / 10))

    # -- robofast's PWI server (a telescope) ---------------------------------------------

    @staticmethod
    async def _status(probe, call) -> dict[str, Any] | None:
        """The PWI server's ``Action("Status")``; None if the telescope has
        none (not robofast's PWI server: ``SupportedActions`` does not list
        it, or cannot be read). Other errors propagate."""
        if call is None:
            return None
        try:
            actions = await probe("SupportedActions")
        except Exception:
            return None
        if "status" not in {str(a).lower() for a in actions or ()}:
            return None
        try:
            text = await call("Action", "Status", "")
        except Exception as exc:
            if _not_implemented(exc):
                return None
            raise
        try:
            st = json.loads(text)
        except (TypeError, ValueError):
            return None
        return st if isinstance(st, dict) else None

    async def _usable(self, probe, call, *, need_homed: bool) -> None:
        """Raise :class:`NotUsable` unless the PWI server's ``Status`` shows
        the mount connected, both axes enabled, (``need_homed``) homed and
        no ``clock_error`` (PWI's own clock wrong)."""
        st = await self._status(probe, call)
        if st is None:
            return
        pwi = st.get("pwi") or {}
        if pwi.get("connected") is False:
            raise NotUsable("PWI is not connected to the mount")
        off = [a for a in ("az", "alt") if pwi.get(f"{a}_enabled") is False]
        if off:
            raise NotUsable(f"the {' and '.join(off)} axis is disabled")
        if need_homed and st.get("homed") is not True:
            raise NotUsable("the mount is not homed")
        if st.get("clock_error"):
            # PWI's own clock is wrong (its RA/Dec gotos point elsewhere; the
            # server refuses them): only a PWI restart (``restart``, or a
            # power cycle with ``requires_pwi_stop``) sets it right.
            raise NotUsable(str(st["clock_error"]))

    def _mount_policy(self, kind: str) -> DevicePolicy:
        """The policy whose mount waits apply: ``kind``'s, or the
        telescope's (another device's rung that restarted PWI), or the
        defaults."""
        pol = self.policies.get(kind)
        if pol is None or kind != "telescope":
            pol = self.policies.get("telescope") or pol
        return pol if pol is not None else DevicePolicy()

    async def _mount_up(self, kind: str, probe, call) -> None:
        """A PWI telescope: MountConnect if PWI is not connected, then (with
        the PWI server's setmodel done) MotorsEnable if either axis is
        disabled, with retries (:meth:`_enable`; module doc)."""
        st = await self._status(probe, call)
        if st is None:
            return
        assert call is not None
        pol = self._mount_policy(kind)
        pwi = st.get("pwi") or {}
        if pwi.get("connected") is False:
            pwi = await self._connect(kind, pol, probe, call)
        if _axes_off(pwi):
            await self._enable(kind, pol, probe, call)

    async def _connect(self, kind: str, pol: DevicePolicy, probe, call) -> dict[str, Any]:
        """``MountConnect``, sleep ``connect_settle`` in full (legacy
        cdk700.py:227), then confirm PWI reports the mount connected
        (polled, at most ``mount_connect_timeout`` more: a controller still
        booting connects late, MINERVA T3/T4 2026-11-26)."""
        await call("Action", "MountConnect", "")
        self.event("recovery_mount_connect", device=kind)
        await self.sleep(pol.connect_settle)
        wait = pol.mount_connect_timeout
        return await self._until(
            probe,
            call,
            lambda p: p.get("connected") is not False,
            wait,
            f"PWI did not connect to the mount within {wait:.0f} s"
            f" (after MountConnect and its {pol.connect_settle:g} s settle)",
        )

    async def _model_quiet(self, kind: str, probe, call) -> None:
        """Until the PWI server's ``setmodel`` (sent when PWI connects to the
        mount) is done: its Status's ``model_busy`` not true, at most
        :data:`MODEL_WAIT` s (then on, with an event). Legacy sent its
        commands one at a time; MINERVA T2 2026-12-04 03:15 had MotorsEnable
        7 s after MountConnect with a setmodel in flight, and an alt drive
        fault (29606)."""
        deadline = self.clock() + MODEL_WAIT
        while True:
            st = await self._status(probe, call) or {}
            if st.get("model_busy") is not True:
                return
            if self.clock() >= deadline:
                self.event("recovery_model_busy", device=kind, waited=MODEL_WAIT)
                log.warning(
                    "%s: setmodel still busy after %.0f s: enabling", self.telescope, MODEL_WAIT
                )
                return
            await self.sleep(1.0)

    async def _enable(self, kind: str, pol: DevicePolicy, probe, call) -> None:
        """``MotorsEnable`` until both axes are enabled with no drive error
        (read once after each full ``enable_settle``), at most
        ``enable_attempts`` times; between two, ``MotorsDisable`` and
        ``enable_retry_delay`` (legacy cdk700.py:837-847 sent it twice per
        initialize, 5 s apart). Waits for the PWI server's setmodel first."""
        n = pol.enable_attempts
        why = ""
        for attempt in range(1, n + 1):
            await self._model_quiet(kind, probe, call)
            await call("Action", "MotorsEnable", "")
            self.event("recovery_motors_enable", device=kind, attempt=attempt, attempts=n)
            await self.sleep(pol.enable_settle)
            pwi = (await self._status(probe, call) or {}).get("pwi") or {}
            off, errs = _axes_off(pwi), _axis_errors(pwi)
            if not off and not errs:
                return
            why = "; ".join(([f"the {' and '.join(off)} axis disabled"] if off else []) + errs)
            self.event(
                "recovery_enable_failed", device=kind, attempt=attempt, attempts=n, error=why
            )
            log.warning("%s: MotorsEnable %d/%d did not take: %s", self.telescope, attempt, n, why)
            if attempt < n:
                await call("Action", "MotorsDisable", "")
                self.event("recovery_motors_disable", device=kind, attempt=attempt)
                await self.sleep(pol.enable_retry_delay)
        raise RuntimeError(f"the axes were not enabled after {n} MotorsEnable: {why}")

    async def _reenable(self, kind: str, pol: DevicePolicy, probe, call) -> None:
        """The ``reenable`` rung (module doc): with PWI connected and an
        axis disabled or reporting a drive error, AbortSlew, hold still,
        MotorsDisable, MountDisconnect, MountConnect, MotorsEnable (with
        retries), each followed by its fixed wait. A drive that lost
        commutation (MINERVA T2 alt 29606, T3 az "Timeout during phase 3",
        2026-12-07) commutates again on the enable, without cutting power."""
        st = await self._status(probe, call)
        if st is None:
            raise Skipped("no Status action (not robofast's PWI server, or it does not answer)")
        assert call is not None
        pwi = st.get("pwi") or {}
        if pwi.get("connected") is not True:
            raise Skipped("PWI is not connected to the mount")
        off, errs = _axes_off(pwi), _axis_errors(pwi)
        if not off and not errs:
            raise Skipped("both axes are enabled, with no drive error")
        with contextlib.suppress(Exception):
            await call("AbortSlew")
        if not await self._held_still(pol, probe, call, pwi):
            raise RuntimeError("the mount did not hold still after AbortSlew: not re-enabling")
        self.event(
            "recovery_reenable",
            device=kind,
            reason="; ".join(([f"{' and '.join(off)} disabled"] if off else []) + errs),
        )
        await call("Action", "MotorsDisable", "")
        self.event("recovery_motors_disable", device=kind)
        await self.sleep(pol.disable_settle)
        await call("Action", "MountDisconnect", "")
        self.event("recovery_mount_disconnect", device=kind)
        await self.sleep(pol.disconnect_settle)
        await self._connect(kind, pol, probe, call)
        await self._enable(kind, pol, probe, call)

    def _connect_wait(self, kind: str) -> float:
        return self._mount_policy(kind).mount_connect_timeout

    async def _until(self, probe, call, ok, timeout: float, why: str) -> dict[str, Any]:
        """Poll the PWI server's ``Status`` until ``ok(pwi)``, at most
        ``timeout`` s (PWI answers MountConnect and MotorsEnable at once and
        acts later); its last ``pwi`` entry."""
        deadline = self.clock() + timeout
        while True:
            pwi = (await self._status(probe, call) or {}).get("pwi") or {}
            if ok(pwi):
                return pwi
            if self.clock() >= deadline:
                raise RuntimeError(why)
            await self.sleep(min(2.0, max(timeout / 20, 0.05)))

    async def _stopped_on_fault(self, pol: DevicePolicy, probe, call) -> str | None:
        """Why the telescope's own outlet may be cycled although the mount is
        not parked (module doc), or None. PWI must be connected (so its
        status is the controller's) and report an axis disabled (a drive
        fault: the cycle is what clears it); the mount is stopped
        (``AbortSlew``, best effort: a home in progress) and must then be
        still -- not tracking, and within ``fault_still_deg`` on both axes
        over ``fault_still_time`` s. MINERVA T3, 2026-11-26: an azimuth
        commutation fault during the ladder's own home left the mount
        unhomed and unparked, and the guard refused the panel cycle that
        clears such a fault."""
        st = await self._status(probe, call)
        pwi = (st or {}).get("pwi") or {}
        if pwi.get("connected") is False:
            return await self._controller_lost(probe, call)
        if pwi.get("connected") is not True:
            return None
        off = [a for a in ("az", "alt") if pwi.get(f"{a}_enabled") is False]
        if not off:
            return None
        assert call is not None
        with contextlib.suppress(Exception):
            await call("AbortSlew")
        if not await self._held_still(pol, probe, call, pwi):
            return None
        errs = [
            f"{axis}: {err[1] or err[0]}"
            for axis, err in (
                ("az", pwi.get("az_motor_error")),
                ("alt", pwi.get("alt_motor_error")),
            )
            if isinstance(err, list | tuple) and len(err) == 2 and err[0]
        ]
        return f"not parked, but stopped with the {' and '.join(off)} axis disabled" + (
            f" ({'; '.join(errs)})" if errs else ""
        )

    async def _held_still(self, pol: DevicePolicy, probe, call, before: dict[str, Any]) -> bool:
        """After an AbortSlew: is the mount, connected and not tracking,
        within ``fault_still_deg`` on both axes of ``before`` (a Status
        ``pwi`` entry) ``fault_still_time`` s later."""
        await self.sleep(pol.fault_still_time)
        now = ((await self._status(probe, call)) or {}).get("pwi") or {}
        if now.get("connected") is not True or now.get("tracking"):
            return False
        for key, wrap in (("alt_deg", None), ("az_deg", 360.0)):
            a, b = before.get(key), now.get(key)
            if not isinstance(a, int | float) or not isinstance(b, int | float):
                return False
            d = abs(b - a)
            if wrap is not None:
                d = min(d, wrap - d)
            if d > pol.fault_still_deg:
                return False
        return True

    async def _controller_lost(self, probe, call) -> str | None:
        """Why the telescope's own outlet may be cycled although the mount is
        not parked, when PWI is not connected to it (module doc), or None:
        PWI answers (the rungs before restarted it) but cannot connect to
        the mount's controller, so nothing drives the mount and only its
        power brings the controller back. MINERVA T4, 2026-11-26: the ACR
        controller dropped off the network with the mount unparked."""
        if call is None:
            return None
        try:
            await call("Action", "MountConnect", "")
        except Exception:
            return None  # PWI itself does not answer: not the controller's fault
        self.event("recovery_mount_connect", device="telescope")
        wait = self._connect_wait("telescope")
        try:
            await self._until(probe, call, lambda p: p.get("connected") is not False, wait, "")
        except RuntimeError:
            return (
                f"not parked, but PWI cannot connect to the mount's controller"
                f" ({wait:.0f} s after MountConnect)"
            )
        return None

    async def _until_still(self, probe, poll: float = 1.0) -> None:
        """Until the mount stops (homing reads as Slewing)."""
        await self.sleep(poll)
        while await probe("Slewing"):
            await self.sleep(poll)

    async def _home(self, kind: str, probe, call) -> None:
        st = await self._status(probe, call)
        if st is None:
            raise Skipped("no Status action (not robofast's PWI server, or it does not answer)")
        assert call is not None
        if st.get("homed") is True:
            raise Skipped("the mount reports itself homed")
        if await probe("CanFindHome") is False:
            raise Skipped("FindHome is not allowed by the server (CanFindHome false)")
        await self._mount_up(kind, probe, call)
        # A mount PWI cannot drive (its controller dropped: MINERVA T2,
        # 2026-11-09) cannot home: fail before unparking it, so it still
        # reads parked for the power cycle that may come next.
        pwi = (await self._status(probe, call) or {}).get("pwi") or {}
        if pwi.get("connected") is False:
            raise RuntimeError("cannot home: PWI is not connected to the mount")
        off = [a for a in ("az", "alt") if pwi.get(f"{a}_enabled") is False]
        if off:
            raise RuntimeError(f"cannot home: the {' and '.join(off)} axis is disabled")
        parked = bool(await probe("AtPark"))
        if parked:
            await call("Unpark")
        pol = self._mount_policy(kind)
        await self._find_home(kind, pol, probe, call, parked)
        # Legacy home() re-initialized a mount whose motors dropped during
        # the home ("Commutation problem?", cdk700.py:2141-2146): an axis
        # lost during it is enabled again, once, and the home sent again.
        pwi = (await self._status(probe, call) or {}).get("pwi") or {}
        off = _axes_off(pwi)
        if off or pwi.get("connected") is False:
            what = f"the {' and '.join(off)} axis" if off else "the mount connection"
            self.event("recovery_home_dropped", device=kind, lost=what, errors=_axis_errors(pwi))
            self.alarm(f"{self.telescope} {kind}: {what} dropped during the home: enabling again")
            await self._mount_up(kind, probe, call)
            await self._find_home(kind, pol, probe, call, parked)
        if parked:
            await call("Park")
            await self._until_still(probe)

    async def _find_home(self, kind: str, pol: DevicePolicy, probe, call, parked: bool) -> None:
        """``FindHome``, and wait (at most ``home_timeout``) for the mount
        to stop."""
        try:
            await call("FindHome")
        except Exception as exc:
            if _not_implemented(exc):
                if parked:
                    await call("Park")
                raise Skipped(f"FindHome not allowed by the server ({exc})") from None
            raise
        self.event("recovery_home", device=kind)
        try:
            async with asyncio.timeout(pol.home_timeout):
                await self._until_still(probe)
        except TimeoutError:
            raise RuntimeError(f"the home did not end within {pol.home_timeout:.0f} s") from None

    async def _powercycles(
        self, kind, pol: DevicePolicy, bound, reconnect, probe, others, call, mount, check
    ) -> None:
        """The ``powercycle`` rung: up to ``powercycle_attempts`` cycles, one
        after another, each bounded by ``bound`` s and followed by the verify
        (and ``check``), until the device is back. Every guard is checked
        again before each attempt (``min_interval`` only before the first: it
        is between climbs). A cycle that did not bring the device back counts
        towards ``max_failed_powercycles``; one that did resets the count.
        An attempt that failed before the PDU cycled the outlet ends the rung
        (the next attempt would meet the same refusal)."""
        attempts = pol.powercycle_attempts
        for attempt in range(1, attempts + 1):
            self._cycled[kind] = False
            try:
                async with asyncio.timeout(bound):
                    await self._rung(
                        "powercycle",
                        kind,
                        pol,
                        reconnect,
                        probe,
                        others,
                        call,
                        mount,
                        attempt=attempt,
                        attempts=attempts,
                    )
                    # A mount whose own power was cut counts only once homed.
                    await self._verify(kind, pol, reconnect, probe, call, homed=True)
                    if check is not None:
                        await check()
            except Skipped:
                raise
            except Exception as exc:
                if not self._cycled.get(kind):
                    raise
                why = str(exc) or type(exc).__name__
                n = self.failed_cycles.get(kind, 0) + 1
                self._set_failed_cycles(kind, n)
                self.event(
                    "recovery_powercycle_failed",
                    device=kind,
                    attempt=attempt,
                    attempts=attempts,
                    in_a_row=n,
                    error=why[:200],
                )
                limit = pol.max_failed_powercycles
                if limit is not None and n >= limit:
                    msg = f"{n} power cycles in a row did not bring it back"
                    self.event(
                        "recovery_powercycle_limit",
                        device=kind,
                        in_a_row=n,
                        max_failed_powercycles=limit,
                        level="warning",
                    )
                    self.alarm(f"{self.telescope} {kind}: {msg}: no more power cycles tonight")
                    raise RuntimeError(f"{msg} (last: {why[:120]})") from None
                if attempt == attempts:
                    raise
                log.warning(
                    "%s %s: power cycle %d/%d did not bring it back: %s",
                    self.telescope,
                    kind,
                    attempt,
                    attempts,
                    why[:200],
                )
                continue
            self._set_failed_cycles(kind, 0)
            return

    async def _rung(
        self,
        rung,
        kind,
        pol: DevicePolicy,
        reconnect,
        probe,
        others,
        call,
        mount=None,
        *,
        attempt: int = 1,
        attempts: int = 1,
    ) -> None:
        if rung == "reconnect":
            await _reconnect(reconnect)
            if kind == "telescope":
                await self._mount_up(kind, probe, call)
            return
        if rung == "home":
            await self._home(kind, probe, call)
            return
        if rung == "reenable":
            await self._reenable(kind, pol, probe, call)
            return
        if rung == "restart":
            assert pol.restart is not None
            out = await self.hook(pol.restart, pol.step_timeout)
            self.event("recovery_restart", device=kind, output=out[-200:])
            settle = pol.restart.get(
                "settle", LEGACY_PWI_START_SETTLE if kind == "telescope" else 0
            )
            if settle:
                await self.sleep(float(settle))
            await _reconnect(reconnect)
            if kind == "telescope":
                await self._mount_up(kind, probe, call)
            return
        assert rung == "powercycle" and pol.powercycle is not None
        await self._may_cycle(kind, pol, probe, others, call, first=attempt == 1)
        pc = pol.powercycle
        pwi = bool(pc.get("requires_pwi_stop"))
        if pwi:
            # Shared power/USB with the mount (module doc): PWI goes down
            # first and is started again whatever the cycle does.
            out = await self.hook(pc["pwi_stop"], pol.step_timeout)
            self.event("recovery_pwi_stop", device=kind, output=out[-200:])
        try:
            self.cycles.setdefault(kind, []).append(self.clock())
            if self.on_cycle is not None:
                try:
                    self.on_cycle(kind)
                except Exception:  # keeping the count must not stop the rung
                    log.exception("%s %s: recording the power cycle", self.telescope, kind)
            switch = int(pc["switch"])
            off_time = pc.get("off_time", LEGACY_OFF_TIME)
            pdu = self.pdu(str(pc["pdu"]))
            if off_time is None:
                await pdu.cycle(switch, action=str(pc.get("action", POWERCYCLE_ACTION)))
            else:
                # Off, off_time s, on (legacy cdk700.py:2105-2107; the PDU's
                # own reboot kept the panel off ~25 s, and the drive manual
                # asks 1-2 min between power cycles). On whatever happens.
                await pdu.off(switch)
                self._cycled[kind] = True
                self.event("recovery_power_off", device=kind, switch=switch, off_time=off_time)
                try:
                    await self.sleep(float(off_time))
                finally:
                    await asyncio.shield(pdu.on(switch))
            self._cycled[kind] = True
            self.event(
                "recovery_powercycle",
                device=kind,
                switch=switch,
                attempt=attempt,
                attempts=attempts,
                off_time=off_time,
            )
            await self.sleep(float(pc.get("boot_time", 60.0)))
        finally:
            if pwi and kind == "telescope":
                await self._pwi_start(kind, pc, pol)
            elif pwi:
                await self._pwi_back(kind, pc, pol, mount)
        await _reconnect(reconnect)
        if kind == "telescope":
            await self._mount_after_cycle(probe, call)

    async def _mount_after_cycle(self, probe, call) -> None:
        """The telescope's own outlet was cycled (module doc): the controller
        lost power and its encoders. On a PWI server: MountConnect,
        MotorsEnable and home; a home the server does not allow fails the
        rung (the mount cannot observe unhomed). Another telescope only has
        to answer."""
        if await self._status(probe, call) is None:
            return
        await self._mount_up("telescope", probe, call)
        try:
            await self._home("telescope", probe, call)
        except Skipped as exc:
            if "reports itself homed" in str(exc):
                return
            raise RuntimeError(f"power-cycled, but the mount cannot be homed: {exc}") from None

    async def _pwi_start(self, kind: str, pc: dict[str, Any], pol: DevicePolicy) -> None:
        out = await self.hook(pc["pwi_start"], pol.step_timeout)
        self.event("recovery_pwi_start", device=kind, output=out[-200:])
        # Legacy startPWI slept 10 s after starting PWI (cdk700.py:2166).
        settle = pc["pwi_start"].get("settle", LEGACY_PWI_START_SETTLE)
        if settle:
            await self.sleep(float(settle))

    async def _pwi_back(
        self, kind: str, pc: dict[str, Any], pol: DevicePolicy, mount: MountAccess | None
    ) -> None:
        """After a power cycle of another device that stopped PWI: start it,
        then bring the mount back (reconnect, MountConnect/MotorsEnable,
        home if allowed). The mount's own state is the telescope's: problems
        are alarmed, and the telescope's next command (and its ladder) deals
        with them."""
        await self._pwi_start(kind, pc, pol)
        if mount is None:
            self.alarm(f"{self.telescope} {kind}: PWI restarted; the mount was not reinitialized")
            return
        try:
            await _reconnect(mount.reconnect)
            await self._mount_up("telescope", mount.probe, mount.call)
            try:
                await self._home("telescope", mount.probe, mount.call)
            except Skipped as exc:
                log.warning("%s: after the %s power cycle, no home: %s", self.telescope, kind, exc)
        except Exception as exc:
            why = str(exc) or type(exc).__name__
            self.event("recovery_mount_after_cycle", device=kind, ok=False, error=why[:200])
            self.alarm(
                f"{self.telescope} {kind}: PWI restarted, mount not reinitialized: {why[:120]}"
            )

    async def _may_cycle(
        self, kind: str, pol: DevicePolicy, probe, others, call=None, *, first: bool = True
    ) -> None:
        """Raise if ``kind`` may not be power-cycled now. ``first``: the
        rung's first attempt (``min_interval`` applies between climbs)."""
        done = self.cycles.get(kind, [])
        failed = self.failed_cycles.get(kind, 0)
        if pol.max_failed_powercycles is not None and failed >= pol.max_failed_powercycles:
            raise RuntimeError(f"{failed} power cycles in a row did not bring it back")
        if pol.max_powercycles is not None and len(done) >= pol.max_powercycles:
            raise RuntimeError(f"already power-cycled {len(done)} time(s) tonight")
        if first and done and self.clock() - done[-1] < pol.min_interval:
            raise RuntimeError(f"power-cycled {self.clock() - done[-1]:.0f} s ago")

        async def read(device: str, member: str) -> Any:
            if device == kind:
                try:
                    return await probe(member)
                except Exception:
                    return None  # the device being cycled cannot answer: skip its checks
            if others is None:
                raise RuntimeError(f"cannot check the {device}")
            return await others(device, member)

        if pol.requires_parked:
            parked = await read("telescope", "AtPark")
            if parked is False and kind == "telescope":
                why = await self._stopped_on_fault(pol, probe, call)
                if why is None:
                    raise RuntimeError("the telescope is not parked")
                self.event("recovery_cycle_unparked", device=kind, reason=why)
            elif parked is False or (parked is None and kind != "telescope"):
                raise RuntimeError("the telescope is not parked")
        if pol.requires_camera_idle:
            if kind == "camera" or others is None:
                state = await read("camera", "CameraState")
            else:
                try:
                    state = await others("camera", "CameraState")
                except GrantRevoked:
                    raise  # fenced, not silent: no cycle
                except Exception as exc:
                    # A camera that cannot answer is not exposing for robofast:
                    # it does not hold back another device's cycle (MINERVA T2
                    # 2026-11-29: a camera disabled for the night blocked the
                    # panel cycle of a mount whose controller had dropped).
                    why = str(exc) or type(exc).__name__
                    log.warning(
                        "%s: %s power cycle: camera not answering, treated as idle: %s",
                        self.telescope,
                        kind,
                        why[:200],
                    )
                    self.event(
                        "recovery_cycle_camera_silent",
                        device=kind,
                        reason="camera not answering: treated as idle",
                        error=why[:200],
                    )
                    state = 0
            if state not in (None, 0) or (state is None and kind != "camera"):
                raise RuntimeError(f"the camera is not idle (state {state})")
        if pol.camera_warm_above is not None:
            temp = await read("camera", "CCDTemperature")
            if temp is not None and float(temp) < pol.camera_warm_above:
                raise RuntimeError(
                    f"the camera is at {float(temp):.1f} C (below {pol.camera_warm_above} C)"
                )
            if temp is None and kind != "camera":
                raise RuntimeError("the camera's temperature is unknown")
