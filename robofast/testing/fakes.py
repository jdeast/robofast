"""Pure-Python stand-in drivers (no HTTP, no simulator).

They expose the same member names the core uses (``ShutterStatus``,
``AbortExposure``, ...) through the same async ``get``/``set``/``call``
protocol as :class:`~robofast.alpaca_client.AlpacaDevice`, and keep time
with ``time.monotonic()``. Each has fault injection:

* ``hang()`` / ``unhang()`` -- every command through the protocol waits until
  released (a device that stops answering);
* ``fail(msg)`` / ``unfail()`` -- every command raises (a device that has
  disappeared or errors);
* ``restart()`` -- its device server restarted: ``Connected`` is false, and
  from then on, as on an Alpaca server, every member but ``Connected``
  raises :class:`~robofast.alpaca_client.NotConnectedException` (0x407)
  while it is (night 2026-11-09/10, T2's PWI server).

Tests read ground truth by touching the members directly, bypassing the gate.

A ``FakeTelescope`` given a :class:`FakePWI` (``tel.pwi = FakePWI()``) is
also robofast's PWI server as the recovery ladder sees it: its
``Action("Status")``, ``MountConnect``, ``MountDisconnect``,
``MotorsEnable``/``MotorsDisable`` and ``FindHome`` over the PWI
simulator's mount model (:class:`~robofast.devices.pwi_sim.CDK700Model`:
drive faults, commutation that needs time after a power on or a connect),
on ``time.monotonic`` (so on a test's virtual clock), and a slew is refused
while an axis is disabled (a park while PWI is not connected to the mount).

``FakeWeather`` backs both ``FakeSafetyMonitor`` and
``FakeObservingConditions``; a test sets it safe/unsafe, or "freezes" it so
``TimeSinceLastUpdate`` grows (a feed that stopped updating).
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import UTC, datetime
from typing import Any

import numpy as np

from robofast.alpaca_client import NotConnectedException
from robofast.imagebytes import ImageArray


class FakeDeviceError(Exception):
    pass


class FakeDevice:
    """The owner's driver protocol (async ``get``/``set``/``call``) over plain
    Python members; every access passes the fault gate first."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hung = threading.Event()
        self._failure: str | None = None
        self.Connected = True
        #: Members but ``Connected`` raise NotConnected while it is false
        #: (set by :meth:`restart`; module doc).
        self.strict_connected = False
        #: Times :meth:`restart` was called.
        self.restarts = 0

    async def _gate(self) -> None:
        while self._hung.is_set():
            await asyncio.sleep(0.01)
        if self._failure is not None:
            raise FakeDeviceError(self._failure)

    def _check_connected(self, member: str) -> None:
        if self.strict_connected and member != "Connected" and not self.Connected:
            raise NotConnectedException(f"{member}: not connected")

    async def get(self, member: str, *, timeout: float | None = None) -> Any:
        await self._gate()
        self._check_connected(member)
        return getattr(self, member)

    async def set(self, member: str, value: Any, *, timeout: float | None = None) -> None:
        await self._gate()
        self._check_connected(member)
        setattr(self, member, value)

    async def call(self, member: str, *args: Any, timeout: float | None = None) -> Any:
        await self._gate()
        self._check_connected(member)
        return getattr(self, member)(*args)

    def restart(self) -> None:
        """Its device server restarted (module doc)."""
        self.restarts += 1
        self.strict_connected = True
        self.Connected = False

    def hang(self) -> None:
        self._hung.set()

    def unhang(self) -> None:
        self._hung.clear()

    def fail(self, msg: str = "device unreachable") -> None:
        self._failure = msg

    def unfail(self) -> None:
        self._failure = None

    @staticmethod
    def _now() -> float:
        return time.monotonic()


class FakeDome(FakeDevice):
    """A shutter that takes ``travel`` seconds to open or close.

    With ``heartbeat_timeout`` it also models the enclosure controller's
    hardware watchdog (the contract is in
    :mod:`robofast.heartbeat_watchdog`): ``Action("Heartbeat", "")``
    restarts a countdown that began at power-on; when it runs out the
    shutter starts closing by itself, and ``OpenShutter`` is refused until
    the pings resume. (Evaluated lazily, but stamped at the moment it ran
    out, so ground-truth timings are exact.)
    """

    def __init__(self, travel: float = 0.2, heartbeat_timeout: float | None = None) -> None:
        super().__init__()
        self._travel = travel
        self._target = 1  # closed
        self._moved_at = -1e9
        self._heartbeat_timeout = heartbeat_timeout
        self._pinged_at = self._now()
        self.watchdog_trips = 0
        self.SupportedActions = [] if heartbeat_timeout is None else ["Heartbeat"]

    def _tripped_at(self) -> float | None:
        """When the watchdog ran out, if it has (call under the lock)."""
        if self._heartbeat_timeout is None:
            return None
        deadline = self._pinged_at + self._heartbeat_timeout
        return deadline if self._now() > deadline else None

    def _watchdog(self) -> None:
        tripped = self._tripped_at()
        if tripped is not None and self._target != 1:
            self._target = 1
            self._moved_at = max(tripped, self._moved_at)
            self.watchdog_trips += 1

    def state(self) -> int:
        """The shutter state, as ground truth (no fault gate)."""
        with self._lock:
            self._watchdog()
            if self._now() - self._moved_at >= self._travel:
                return self._target
            return 2 if self._target == 0 else 3

    #: Test hook: what ShutterStatus reports instead of the real state, an
    #: int (e.g. 4 = shutterError) or a str (raise that as a device error).
    status_override: int | str | None = None

    @property
    def ShutterStatus(self) -> int:
        override = self.status_override
        if isinstance(override, str):
            raise FakeDeviceError(override)
        return self.state() if override is None else override

    def _move(self, target: int) -> None:
        with self._lock:
            if self._target != target:
                self._target = target
                self._moved_at = self._now()

    def Action(self, action: str, parameters: str = "") -> str:
        if self._heartbeat_timeout is None or action.lower() != "heartbeat":
            raise FakeDeviceError(f"action {action!r} not supported")
        with self._lock:
            self._watchdog()  # a late ping does not undo a trip that happened
            self._pinged_at = self._now()
        return "ok"

    def OpenShutter(self) -> None:
        with self._lock:
            self._watchdog()
            if self._tripped_at() is not None:
                raise FakeDeviceError("heartbeat lost: the watchdog holds the shutter closed")
        self.opens += 1
        self._move(0)

    #: How many times OpenShutter was accepted.
    opens = 0

    def CloseShutter(self) -> None:
        self._move(1)


class FakePWI:
    """robofast's PWI server's mount actions over a simulated CDK700 (module
    doc). ``model_time``: after each ``MountConnect`` the server's
    ``setmodel`` reads as in flight (Status ``model_busy``) this long (s).
    ``actions`` records every action and method, with its time."""

    ACTIONS = ("status", "mountconnect", "mountdisconnect", "motorsenable", "motorsdisable")

    def __init__(self, model: Any = None, *, model_time: float = 0.0) -> None:
        from robofast.devices.pwi_sim import CDK700Model

        self.model = model or CDK700Model(ready=True, homed=True, home_time=40.0)
        self.model_time = model_time
        self._model_until = -1e9
        self.actions: list[tuple[float, str]] = []

    def status(self) -> dict[str, Any]:
        m = self.model
        with m.lock:
            m.tick()

            def err(axis: str) -> list[Any]:
                return list(m.motor_errors.get(axis, (0, "No error")))

            return {
                "pwi": {
                    "connected": m.connected,
                    "az_enabled": m.enabled[0],
                    "alt_enabled": m.enabled[1],
                    "tracking": m.tracking,
                    "alt_deg": m.alt,
                    "az_deg": m.az,
                    "finding_home": m.homing,
                    "homed": m.homed,
                    "alt_motor_error": err("alt"),
                    "az_motor_error": err("azm"),
                },
                "homed": m.homed,
                "model_busy": m.connected and time.monotonic() < self._model_until,
            }

    def ready(self) -> str | None:
        """Why the mount cannot move, or None."""
        st = self.status()["pwi"]
        if not st["connected"]:
            return "PWI is not connected to the mount"
        off = [a for a in ("az", "alt") if not st[f"{a}_enabled"]]
        if off:
            return f"the {' and '.join(off)} axis motor is disabled"
        return None

    def moving(self) -> bool:
        m = self.model
        with m.lock:
            m.tick()
            return m.homing or m.slewing

    def action(self, name: str, parameters: str = "") -> str:
        key = name.lower()
        if key != "status":
            self.actions.append((time.monotonic(), name))
        m = self.model
        with m.lock:
            m.tick()
            if key == "status":
                return json.dumps(self.status())
            if key == "mountconnect":
                m.connect()
                self._model_until = time.monotonic() + self.model_time
            elif key == "mountdisconnect":
                if m.tracking or m.homing:
                    raise FakeDeviceError("MountDisconnect: the mount is tracking or homing")
                m.disconnect()
            elif key == "motorsenable":
                if not m.connected:
                    raise FakeDeviceError("MotorsEnable: PWI is not connected")
                m.enable()
            else:
                m.disable()
        return ""

    def find_home(self) -> None:
        why = self.ready()
        if why:
            raise FakeDeviceError(f"FindHome: {why}")
        self.actions.append((time.monotonic(), "FindHome"))
        with self.model.lock:
            self.model.find_home()


class FakeTelescope(FakeDevice):
    def __init__(self, slew_time: float = 0.3, park_time: float = 0.3) -> None:
        super().__init__()
        self.derotating: dict[str, bool] = {}
        self.derotate_stops: list[str] = []
        self._slew_time = slew_time
        self._park_time = park_time
        self._parked = True
        self._park_until = 0.0
        self._slew_until = 0.0
        self._tracking = False
        self.SiteLatitude = 31.68
        self.ra = 0.0
        self.dec = 0.0
        #: ASCOM EquatorialSystem: 2 = J2000.
        self.EquatorialSystem = 2
        self.DriverInfo = "FakeTelescope 1.0"
        self.Altitude = 60.0
        self.Azimuth = 120.0
        #: ASCOM tracking-rate offsets (set only where the Can... say so).
        self.CanSetRightAscensionRate = False
        self.CanSetDeclinationRate = False
        self._ra_rate = 0.0
        self._dec_rate = 0.0
        #: Every rate set, in order: (RightAscensionRate, DeclinationRate).
        self.rate_log: list[tuple[str, float]] = []
        #: Every SlewToCoordinatesAsync, in order: (ra hours, dec deg).
        self.slews: list[tuple[float, float]] = []

    @property
    def RightAscensionRate(self) -> float:
        return self._ra_rate

    @RightAscensionRate.setter
    def RightAscensionRate(self, value: float) -> None:
        if not self.CanSetRightAscensionRate:
            raise FakeDeviceError("PropertyNotImplemented: RightAscensionRate")
        self._ra_rate = float(value)
        self.rate_log.append(("ra", self._ra_rate))

    @property
    def DeclinationRate(self) -> float:
        return self._dec_rate

    @DeclinationRate.setter
    def DeclinationRate(self, value: float) -> None:
        if not self.CanSetDeclinationRate:
            raise FakeDeviceError("PropertyNotImplemented: DeclinationRate")
        self._dec_rate = float(value)
        self.rate_log.append(("dec", self._dec_rate))

    @property
    def RightAscension(self) -> float:
        return self.ra

    @property
    def Declination(self) -> float:
        return self.dec

    @property
    def AtPark(self) -> bool:
        return self._parked and self._now() >= self._park_until

    @property
    def Slewing(self) -> bool:
        if self.pwi is not None and self.pwi.moving():
            return True
        return self._now() < max(self._slew_until, self._park_until)

    @property
    def SiderealTime(self) -> float:
        return (self._now() / 3600.0) % 24.0

    @property
    def Tracking(self) -> bool:
        return self._tracking

    @Tracking.setter
    def Tracking(self, value: bool) -> None:
        if self._parked:
            raise FakeDeviceError("parked")
        self._tracking = bool(value)

    def Unpark(self) -> None:
        self._parked = False

    def Park(self) -> None:
        if self.pwi is not None and not self.pwi.status()["pwi"]["connected"]:
            # robofast's PWI server, as on MINERVA T4 n20261215.
            raise FakeDeviceError("Park: PWI is not connected to the mount (Action MountConnect)")
        self._tracking = False
        self._slew_until = 0.0
        self._parked = True
        self._park_until = self._now() + self._park_time

    def AbortSlew(self) -> None:
        self._slew_until = 0.0
        if self.pwi is not None:
            with self.pwi.model.lock:
                self.pwi.model.stop()

    def SlewToCoordinatesAsync(self, ra: float, dec: float) -> None:
        if self._parked:
            raise FakeDeviceError("parked")
        why = self.pwi.ready() if self.pwi is not None else None
        if why:
            raise FakeDeviceError(f"SlewToCoordinatesAsync: {why}")
        self.ra, self.dec = ra, dec
        self._slew_until = self._now() + self._slew_time
        self.slews.append((ra, dec))

    #: The Alpaca Action that selects an M3 port (None: no port selection);
    #: its parameter is the port name, one of ``ports``.
    port_action: str | None = None
    ports: tuple[str, ...] = ("1", "2")
    port: str | None = None
    #: PWI2's ``altaz_derotate`` per port (on until ``RotatorDerotateStop``;
    #: a test sets it again to mimic a PWI restart). ``derotate_error``:
    #: that Action fails with it. ``derotate_stops``: the ports it stopped.
    #: (``derotating`` and ``derotate_stops`` are set per instance in __init__.)
    derotate_error: str | None = None
    #: robofast's PWI server's mount (module doc); None: not a PWI server.
    pwi: FakePWI | None = None

    @property
    def SupportedActions(self) -> list[str]:
        return (
            ["Status", "MountConnect", "MountDisconnect", "MotorsEnable", "MotorsDisable"]
            if (self.pwi is not None)
            else []
        )

    @property
    def CanFindHome(self) -> bool:
        return self.pwi is not None

    def FindHome(self) -> None:
        if self.pwi is None:
            raise FakeDeviceError("NotImplemented: FindHome")
        self.pwi.find_home()

    def Action(self, action: str, parameters: str = "") -> str:
        if self.pwi is not None and action.lower() in FakePWI.ACTIONS:
            return self.pwi.action(action, parameters)
        if self.port_action is not None and action == "RotatorDerotateStop":
            if self.derotate_error is not None:
                raise FakeDeviceError(self.derotate_error)
            port = parameters or self.port or ""
            if port not in self.ports:
                raise FakeDeviceError(f"no port {port!r}")
            self.derotating = {**self.derotating, port: False}
            self.derotate_stops = [*self.derotate_stops, port]
            return json.dumps({"port": port, "verified": True})
        if self.port_action is None or action != self.port_action:
            raise FakeDeviceError(f"ActionNotImplemented: {action}")
        if parameters not in self.ports:
            raise FakeDeviceError(f"no port {parameters!r}")
        self.port = parameters
        return ""


class FakeFocuser(FakeDevice):
    def __init__(self, position: int = 12345, temperature: float = 8.5) -> None:
        super().__init__()
        self.Position = position
        self.Temperature = temperature


class FakeFilterWheel(FakeDevice):
    """A filter wheel that takes ``move_time`` seconds per move; ``Position``
    reads -1 while it moves (as the ASCOM interface says)."""

    def __init__(self, names: tuple[str, ...] = ("B", "V", "R", "I"), move_time: float = 0.1):
        super().__init__()
        self.Names = list(names)
        self._move_time = move_time
        self._position = 0
        self._until = 0.0
        self.moves = 0

    @property
    def Position(self) -> int:
        return -1 if self._now() < self._until else self._position

    @Position.setter
    def Position(self, value: int) -> None:
        if not 0 <= value < len(self.Names):
            raise FakeDeviceError(f"no position {value}")
        self._position = int(value)
        self._until = self._now() + self._move_time
        self.moves += 1


class FakeCamera(FakeDevice):
    """A camera whose image is ``NumX x NumY`` UInt16 pixels (value: the
    exposure number), with the state members the frame pipeline reads.
    ``image_error`` makes ``ImageArray`` raise; ``download_time`` delays it.
    ``stale_ready`` acts like Andor's ASCOM driver: ``ImageReady`` stays true
    (the previous image) while the next exposure runs.

    Cooling: ``CCDTemperature`` heads for ``SetCCDTemperature`` while
    ``CoolerOn`` (no colder than ``coldest``, the most the cooler can do),
    else for ``ambient``, at ``cooling_rate`` C/s (None: at once); setting
    ``CCDTemperature`` puts the CCD there now (a test's hook).
    ``cooler_off_on_connect`` acts like MINERVA T1's Andor ASCOM driver:
    connecting it (``Connected`` false -> true) switches the cooler off.
    ``can_cool`` False: ``CanSetCCDTemperature`` reads false."""

    def __init__(self, numx: int = 32, numy: int = 24) -> None:
        super().__init__()
        self._state = 0
        self._ends = 0.0
        self._ready = False
        self._image = 0  # the exposure number of the image held
        self.stale_ready = False
        self.exposures_started = 0
        self.exposures_aborted = 0
        self.Name = "FakeCamera"
        self.SensorName = "FakeSensor"
        self.CameraXSize, self.CameraYSize = numx, numy
        self.NumX, self.NumY = numx, numy
        self.StartX = self.StartY = 0
        self.BinX = self.BinY = 1
        self.PixelSizeX = self.PixelSizeY = 9.0
        self.ElectronsPerADU = 1.5
        self.MaxADU = 65535
        self.ReadoutModes = ["Normal", "Fast"]
        self.ReadoutMode = 0
        self.cooling_rate: float | None = None
        self.coldest: float | None = None
        self.ambient = 15.0
        self.cooler_off_on_connect = False
        self.can_cool = True
        self._connected = True
        self._ccd = -20.0
        self._ccd_t = self._now()
        self.SetCCDTemperature = -20.0
        self.CoolerOn = True
        #: Times the cooler was switched on (``CoolerOn = True``) from off.
        self.cooler_switched_on = 0
        self.CoolerPower = 40.0
        self.Gain = 1
        self.Offset = 10
        self.LastExposureStartTime: str | None = None
        self.LastExposureDuration: float | None = None
        #: The camera's UTC clock (``LastExposureStartTime``); a simulation
        #: injects its own (robofast.clock).
        self.clock: Any = lambda: datetime.now(UTC)
        self.image_error: str | None = None
        self.download_time = 0.0
        self.downloads = 0

    # -- connection and cooling ------------------------------------------------------

    async def connect(self, *, timeout: float | None = None) -> None:
        """As :meth:`robofast.alpaca_client.AlpacaDevice.connect`."""
        await self._gate()
        if not self.Connected:
            self.Connected = True

    @property
    def Connected(self) -> bool:
        return self._connected

    @Connected.setter
    def Connected(self, value: bool) -> None:
        value = bool(value)
        was = getattr(self, "_connected", True)
        if value and not was and getattr(self, "cooler_off_on_connect", False):
            self._settle()
            self._cooler = False
        self._connected = value

    @property
    def CanSetCCDTemperature(self) -> bool:
        return self.can_cool

    @property
    def CoolerOn(self) -> bool:
        return self._cooler

    @CoolerOn.setter
    def CoolerOn(self, value: bool) -> None:
        if hasattr(self, "_cooler"):
            self._settle()
            if value and not self._cooler:
                self.cooler_switched_on += 1
        self._cooler = bool(value)

    def _target(self) -> float:
        if not self._cooler:
            return self.ambient
        sp = float(self.SetCCDTemperature)
        return sp if self.coldest is None else max(sp, self.coldest)

    def _settle(self) -> None:
        """Bring ``_ccd`` up to now."""
        now = self._now()
        target = self._target()
        if self.cooling_rate is None:
            self._ccd = target
        else:
            step = self.cooling_rate * (now - self._ccd_t)
            self._ccd = (
                target
                if abs(target - self._ccd) <= step
                else (self._ccd + step * (1 if target > self._ccd else -1))
            )
        self._ccd_t = now

    @property
    def CCDTemperature(self) -> float:
        self._settle()
        return self._ccd

    @CCDTemperature.setter
    def CCDTemperature(self, value: float) -> None:
        self._ccd, self._ccd_t = float(value), self._now()

    @property
    def ImageArray(self) -> ImageArray:
        if self.image_error is not None:
            raise FakeDeviceError(self.image_error)
        if not self._ready:
            raise FakeDeviceError("no image available")
        self.downloads += 1
        data = np.full((self.NumX, self.NumY), self._image, dtype="<u2")
        data[self.NumX - 1, 0] = 1000  # x = last, y = 0: FITS row 0, last column
        return ImageArray(data, 8, "imagebytes", data.nbytes + 44)

    async def get(self, member: str, *, timeout: float | None = None) -> Any:
        if member == "ImageArray" and self.download_time:
            await asyncio.sleep(self.download_time)
        return await super().get(member, timeout=timeout)

    def _update(self) -> None:
        if self._state == 2 and self._now() >= self._ends:
            self._state = 0
            self._ready = True
            self._image = self.exposures_started

    @property
    def CameraState(self) -> int:
        self._update()
        return self._state

    @property
    def ImageReady(self) -> bool:
        self._update()
        return self._ready

    def StartExposure(self, duration: float, light: bool) -> None:
        self._update()
        if self._state != 0:
            raise FakeDeviceError("camera busy")
        self._state = 2
        self._ready = self._ready and self.stale_ready
        self._ends = self._now() + duration
        self.exposures_started += 1
        start = self.clock()
        self.LastExposureStartTime = start.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        self.LastExposureDuration = float(duration)

    def AbortExposure(self) -> None:
        self._update()
        if self._state != 0:
            self.exposures_aborted += 1
        self._state = 0
        self._ready = False

    def StopExposure(self) -> None:
        self._update()
        if self._state != 0:
            self._state = 0
            self._ready = True
            self._image = self.exposures_started


class FakeWeather:
    """Shared state behind the fake SafetyMonitor/ObservingConditions."""

    def __init__(self, safe: bool = True) -> None:
        self._lock = threading.Lock()
        self.safe = safe
        #: The weather bridge's reasons, as the SafetyMonitor's
        #: ``Action("WeatherStatus")`` serves them (robofast.weather_server).
        self.reasons: list[str] = []
        self.frozen_at: float | None = None
        self.last_update = time.monotonic()

    def set_safe(self, safe: bool) -> None:
        with self._lock:
            self.safe = safe
            if self.frozen_at is None:
                self.last_update = time.monotonic()

    def freeze(self) -> None:
        """The feed stops updating; its last value stays (and goes stale)."""
        with self._lock:
            self.frozen_at = time.monotonic()

    def thaw(self) -> None:
        with self._lock:
            self.frozen_at = None
            self.last_update = time.monotonic()

    def age(self) -> float:
        with self._lock:
            if self.frozen_at is None:
                self.last_update = time.monotonic()
            return time.monotonic() - self.last_update


class FakeSafetyMonitor(FakeDevice):
    def __init__(self, weather: FakeWeather) -> None:
        super().__init__()
        self._weather = weather

    @property
    def IsSafe(self) -> bool:
        return self._weather.safe

    def Action(self, name: str, params: str = "") -> str:
        if name.lower() != "weatherstatus":
            raise FakeDeviceError(f"action {name!r} not supported")
        return json.dumps({"safe": self._weather.safe, "reasons": list(self._weather.reasons)})


class FakeObservingConditions(FakeDevice):
    def __init__(self, weather: FakeWeather) -> None:
        super().__init__()
        self._weather = weather
        self.Humidity = 30.0
        self.Temperature = 11.5

    def TimeSinceLastUpdate(self, sensor: str) -> float:
        return self._weather.age()
