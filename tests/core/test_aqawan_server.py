"""The Aqawan Alpaca Dome server, end to end against the PAC simulator.

Fast tier: the simulator and the server run in this process (on their own
threads) and are driven through robofast's own Alpaca client and
:class:`~robofast.owner.DeviceOwner`, then by the safety supervisor,
in-process and as its own (killed) process. Nothing here leaves loopback.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest

from robofast import (
    DeviceOwner,
    NotAuthorized,
    Observation,
    SafetyConfig,
    SafetySupervisor,
    Sequencer,
    SequencerConfig,
    Timeline,
)
from robofast.alpaca import alpaca_owner
from robofast.alpaca_client import (
    AlpacaDevice,
    DriverException,
    InvalidOperationException,
    NotConnectedException,
    NotImplementedException,
)
from robofast.devices.aqawan_pac import HardwareNotAllowed, PACError, parse_status
from robofast.devices.aqawan_server import (
    CLOSED,
    CLOSING,
    ERROR,
    OPEN,
    OPENING,
    Aqawan,
    AqawanConfig,
    AqawanServer,
    aggregate,
    parse_error_names,
)
from robofast.devices.aqawan_sim import AqawanSim, InProcessPAC
from robofast.lease_client import RemoteSupervisor
from robofast.modes import modes_from_config
from robofast.registry import Telemetry, ValueRegistry
from robofast.safety import AUTO_CLEAR_PREFIX, ENCLOSURE_MEMBERS, mentions_estop
from robofast.supervisor_service import SupervisorServer
from robofast.testing.alpaca_server import FakeAlpacaServer
from robofast.testing.checks import wait_until
from robofast.testing.fakes import (
    FakeCamera,
    FakeObservingConditions,
    FakeSafetyMonitor,
    FakeTelescope,
    FakeWeather,
)
from robofast.testing.processes import ROOT, Service, SupervisorProcess

from .conftest import FAST_REMOTE, FAST_SAFETY, FAST_SEQ

NOT_LOOPBACK = "192.0.2.1"  # RFC 5737 documentation address; never contacted
TRAVEL = 0.3
PAC_FAST = dict(connect_timeout=1.0, command_timeout=2.0, resend_after=0.15, idle_end=0.1)


def server_config(sim: AqawanSim, **kw) -> AqawanConfig:
    pac_kw = kw.pop("pac_kw", {})
    base = {
        "name": "test",
        "open_order": [1, 2],
        "listen": "127.0.0.1:0",
        "pac": {"host": "127.0.0.1", "port": sim.port, **PAC_FAST, **pac_kw},
        "status_max_age": 0.1,
        "poll_interval": 0.05,
        "start_grace": 1.0,
        "shutter_open_timeout": 5.0,
        "request_timeout": 3.0,
        # Off unless a test is about it ("routine CLEAR_FAULTS" below), so a
        # fault injected here stays until the test clears it.
        "clear_faults_interval": None,
    }
    return AqawanConfig.from_dict({**base, **kw})


@dataclass
class Rig:
    sim: AqawanSim
    server: AqawanServer
    owners: list[DeviceOwner] = field(default_factory=list)

    def owner(self, name: str = "dome") -> DeviceOwner:
        o = alpaca_owner(
            name,
            "dome",
            self.server.address,
            Timeline(),
            default_timeout=4.0,
            privileged_members=ENCLOSURE_MEMBERS,
        )
        self.owners.append(o)
        return o

    def dome(self):
        return self.owner().grant("test", privileged=True)

    def opened_at(self, command: str) -> float:
        return next(t for t, c in self.sim.log if c == command)


@pytest.fixture
async def make_rig():
    rigs: list[Rig] = []

    def build(sim_kw: dict | None = None, *, before_start=None, **config) -> Rig:
        """``before_start(sim)`` runs before the server starts (e.g. a fault
        already latched, so no server pass can straddle its arrival)."""
        sim_kw = {"open_time": TRAVEL, "close_time": TRAVEL, "settle": 0.05, **(sim_kw or {})}
        sim = AqawanSim(**sim_kw).start()
        if before_start is not None:
            before_start(sim)
        try:
            server = AqawanServer(server_config(sim, **config)).start()
        except BaseException:
            sim.stop()
            raise
        rig = Rig(sim, server)
        rigs.append(rig)
        return rig

    yield build
    for rig in rigs:
        for o in rig.owners:
            o.close()
        await asyncio.sleep(0)
        rig.server.stop()
        rig.sim.stop()


async def until_status(dome, state: int, timeout: float) -> float:
    t0 = time.monotonic()
    while (s := await dome.get("ShutterStatus")) != state:
        if time.monotonic() - t0 > timeout:
            raise AssertionError(f"ShutterStatus {s}, wanted {state}")
        await asyncio.sleep(0.05)
    return time.monotonic() - t0


# -- the Dome members ---------------------------------------------------------------


async def test_open_and_close_in_the_legacy_order(make_rig):
    rig = make_rig({"heartbeat_timeout": 30.0}, open_order=[2, 1])
    dome = rig.dome()
    assert await dome.get("ShutterStatus") == CLOSED
    assert await dome.get("CanSetShutter") is True and await dome.get("CanSetAzimuth") is False
    # The PAC refuses to open until it has had a heartbeat; the caller sees why.
    with pytest.raises(DriverException, match="Heartbeat timer expired"):
        await dome.call("OpenShutter")
    assert (await dome.call("Action", "Heartbeat", "")).startswith(
        "Success=TRUE"
    )  # + the PAC's time
    await dome.call("OpenShutter")
    assert await dome.get("ShutterStatus") == OPENING
    assert await dome.get("Slewing") is True
    await until_status(dome, OPEN, 5)
    assert rig.sim.open() and await dome.get("Slewing") is False
    cmds = rig.sim.commands()
    assert "LIGHTS_OFF" in cmds
    # Shutter 2 first, and shutter 1 only once shutter 2 had finished opening.
    assert cmds.index("OPEN_SHUTTER_2") < cmds.index("OPEN_SHUTTER_1")
    assert rig.opened_at("OPEN_SHUTTER_1") - rig.opened_at("OPEN_SHUTTER_2") >= TRAVEL
    assert "OPEN_SHUTTERS" not in cmds

    await dome.call("CloseShutter")
    assert await dome.get("ShutterStatus") == CLOSING
    await until_status(dome, CLOSED, 5)
    assert rig.sim.closed() and "CLOSE_SEQUENTIAL" in rig.sim.commands()


async def test_failed_first_shutter_stops_the_sequence(make_rig):
    rig = make_rig({"heartbeat_timeout": None, "open_time": 1.0}, open_order=[1, 2])
    dome = rig.dome()
    await dome.call("OpenShutter")
    await asyncio.sleep(0.3)
    rig.sim.set_fault("Estop active", clearable=False)  # shutter 1 stops part-way
    await until_status(dome, ERROR, 3)
    await asyncio.sleep(0.5)
    assert "OPEN_SHUTTER_2" not in rig.sim.commands()
    assert rig.sim.shutter_states() == ("STOPPED", "CLOSED")
    # The PAC refuses to move under an E-stop; the close reports its reason.
    with pytest.raises(DriverException, match="Estop active"):
        await dome.call("CloseShutter")
    rig.sim.set_fault(None)
    await dome.call("CloseShutter")
    await until_status(dome, CLOSED, 5)


@pytest.mark.parametrize(
    "inject, why",
    [
        (lambda s: s.set_fault("Estop active"), "Fault=True"),
        (lambda s: s.set_error("motor overcurrent"), "Error=True"),
        (lambda s: s.set_door("EntryDoor2", "OPEN"), "EntryDoor2 is OPEN"),
        (lambda s: s.set_op_mode("MANUAL"), "MANUAL"),
    ],
    ids=["fault", "error", "door", "manual"],
)
async def test_open_refused_by_interlocks(make_rig, inject, why):
    rig = make_rig({"heartbeat_timeout": None}, interlock_doors=["EntryDoor2"])
    inject(rig.sim)
    dome = rig.dome()
    with pytest.raises(InvalidOperationException, match=why):
        await dome.call("OpenShutter")
    assert not [c for c in rig.sim.commands() if c.startswith("OPEN")]


async def test_doors_are_not_interlocked_by_default(make_rig):
    """Door state does not matter for observing (JDE, 2026-10-31)."""
    assert AqawanConfig("a", (1, 2)).interlock_doors == ()
    rig = make_rig({"heartbeat_timeout": None})
    rig.sim.set_door("EntryDoor1", "OPEN")
    rig.sim.set_door("PanelDoor", "OPEN")
    dome = rig.dome()
    await dome.call("OpenShutter")
    await until_status(dome, OPEN, 5)


async def test_close_cancels_an_open_sequence(make_rig):
    rig = make_rig({"heartbeat_timeout": None, "open_time": 0.6})
    dome = rig.dome()
    await dome.call("OpenShutter")
    await asyncio.sleep(0.2)
    await dome.call("CloseShutter")
    await until_status(dome, CLOSED, 5)
    await asyncio.sleep(1.0)  # the sequence must not carry on to shutter 2
    assert rig.sim.closed()
    cmds = rig.sim.commands()
    assert "OPEN_SHUTTER_2" not in cmds and cmds.count("CLOSE_SEQUENTIAL") == 1


async def test_abortslew_sends_stop(make_rig, caplog):
    caplog.set_level("INFO", logger="robofast.devices.aqawan_server")
    rig = make_rig({"heartbeat_timeout": None, "open_time": 1.0})
    dome = rig.dome()
    await dome.call("OpenShutter")
    await asyncio.sleep(0.2)
    await dome.call("AbortSlew")
    cmds = rig.sim.commands()
    assert "STOP" in cmds
    # STATUS is re-read after STOP, and the (unknown) raw string is logged.
    assert cmds[cmds.index("STOP") + 1] == "STATUS"
    assert rig.sim.shutter_states()[0] == "STOPPED"
    assert "after STOP: Shutter1='STOPPED'" in caplog.text
    assert "unrecognised shutter state Shutter1='STOPPED'" in caplog.text
    await until_status(dome, ERROR, 2)  # neither open nor closed
    # Logged once per distinct value, not on every poll.
    await asyncio.sleep(0.3)
    await dome.get("ShutterStatus")
    assert caplog.text.count("unrecognised shutter state") == 1


async def test_hung_pac_is_bounded(make_rig):
    rig = make_rig({"heartbeat_timeout": None})
    dome = rig.dome()
    assert await dome.get("ShutterStatus") == CLOSED
    await asyncio.sleep(0.2)
    rig.sim.set_mode("hang")
    for member in ("ShutterStatus", "CloseShutter"):
        t0 = time.monotonic()
        with pytest.raises(DriverException):
            if member == "ShutterStatus":
                await dome.get(member)
            else:
                await dome.call(member)
        assert time.monotonic() - t0 < 3.5, member
    rig.sim.set_mode("ok")
    assert await dome.get("ShutterStatus") == CLOSED


async def test_garbled_status_is_an_error_not_a_state(make_rig):
    rig = make_rig({"heartbeat_timeout": None})
    rig.sim.set_mode("garble")
    with pytest.raises(DriverException, match="missing"):
        await rig.dome().get("ShutterStatus")


async def test_actions_and_unimplemented_members(make_rig):
    rig = make_rig({"heartbeat_timeout": None})
    dome = rig.dome()
    actions = await dome.get("SupportedActions")
    assert "Heartbeat" in actions
    status = json.loads(await dome.call("Action", "Status", ""))
    assert status["shutter1"] == "CLOSED" and status["fault"] is False
    rig.sim.set_fault("Estop active")
    assert "Estop active" in await dome.call("Action", "GetFaults", "")
    for member in ("Azimuth", "Altitude"):
        with pytest.raises(NotImplementedException):
            await dome.get(member)


async def test_read_only_server_sends_only_queries(make_rig):
    """A shadow server (read_only) for a PAC another controller owns: status
    and faults are served; every command is refused before the wire."""
    rig = make_rig({"heartbeat_timeout": None}, read_only=True)
    dome = rig.dome()
    assert await dome.get("ShutterStatus") == CLOSED
    status = json.loads(await dome.call("Action", "Status", ""))
    assert status["shutter1"] == "CLOSED"
    rig.sim.set_fault("Estop active")
    assert "Estop active" in await dome.call("Action", "GetFaults", "")
    for member in ("OpenShutter", "CloseShutter", "AbortSlew"):
        with pytest.raises(InvalidOperationException, match="read-only"):
            await dome.call(member)
    for action in ("Heartbeat", "ClearFaults"):
        with pytest.raises(InvalidOperationException, match="read-only"):
            await dome.call("Action", action, "test")
    # The client refuses too, whatever the caller.
    from robofast.devices.aqawan_pac import PACReadOnly

    with pytest.raises(PACReadOnly):
        await rig.server.aqawan.pac.command("HEARTBEAT")
    assert set(rig.sim.commands()) <= {"STATUS", "GET_FAULTS", "GET_ERRORS"}
    with pytest.raises(ValueError, match="read_only"):
        AqawanConfig.from_dict(
            {
                "name": "a",
                "open_order": [1, 2],
                "read_only": True,
                "emergency_close": {"token_sha256": ["0" * 64], "log": "x.jsonl"},
            }
        )


async def faults_text(dome, timeout: float = 2.0) -> dict:
    """The Faults action, once the PAC's fault text has been fetched."""
    t0 = time.monotonic()
    while True:
        f = json.loads(await dome.call("Action", "Faults", ""))
        if f["faults"] or time.monotonic() - t0 > timeout:
            return f
        await asyncio.sleep(0.05)


async def test_fault_is_a_separate_axis_from_position(make_rig):
    """JDE 2026-10-31: "closed and fault" and "open and fault" are different
    states; only the second is shutterError (so the supervisor closes)."""
    rig = make_rig({"heartbeat_timeout": None})
    dome = rig.dome()
    actions = await dome.get("SupportedActions")
    assert "Faults" in actions and "ClearFaults" in actions
    f = json.loads(await dome.call("Action", "Faults", ""))
    pac = f.pop("pac")  # the same STATUS's readings, for telemetry (below)
    assert pac["temperatures"]["encl"] == 12.0 and pac["fault"] is False
    assert f == {
        "fault": False,
        "error": False,
        "faults": None,
        "errors": None,
        "estop": False,
        "shutters": ["CLOSED", "CLOSED"],
    }
    # Closed and fault: the position stays closed; the channel says fault.
    rig.sim.set_fault("Estop active")
    await asyncio.sleep(0.15)
    assert await dome.get("ShutterStatus") == CLOSED
    f = await faults_text(dome)
    assert f["fault"] is True and "Estop active" in f["faults"]
    assert f["shutters"] == ["CLOSED", "CLOSED"] and f["estop"] is True
    with pytest.raises(InvalidOperationException, match="Fault=True"):
        await dome.call("OpenShutter")
    # Open and fault: shutterError; the close still goes through.
    rig.sim.set_fault(None)
    await asyncio.sleep(0.15)
    await dome.call("OpenShutter")
    await until_status(dome, OPEN, 5)
    rig.sim.set_fault("Motor overload", blocks_motion=False)
    await until_status(dome, ERROR, 2)
    f = await faults_text(dome)
    assert f["fault"] is True and f["shutters"] == ["OPEN", "OPEN"]
    assert "Motor overload" in f["faults"] and f["estop"] is False
    await dome.call("CloseShutter")
    await until_status(dome, CLOSED, 5)  # closed (and still faulted)
    assert json.loads(await dome.call("Action", "Faults", ""))["fault"] is True


async def test_clear_faults_is_privileged_and_needs_the_enclosure_closed(make_rig, caplog):
    caplog.set_level("INFO", logger="robofast.devices.aqawan_server")
    rig = make_rig({"heartbeat_timeout": None})
    owner = rig.owner()
    safety = owner.grant("safety", privileged=True)
    sequencer = owner.grant("sequencer")
    with pytest.raises(NotAuthorized):
        await sequencer.call("Action", "ClearFaults", "sneaky")
    await safety.call("OpenShutter")
    await until_status(safety, OPEN, 5)
    rig.sim.set_fault("Motor overload", blocks_motion=False)
    with pytest.raises(InvalidOperationException, match="not closed"):
        await safety.call("Action", "ClearFaults", "jde: testing")
    assert "CLEAR_FAULTS" not in rig.sim.commands()
    await safety.call("CloseShutter")
    await until_status(safety, CLOSED, 5)
    reply = await safety.call("Action", "ClearFaults", "jde: testing")
    assert "Success=TRUE" in reply and rig.sim.fault is None
    cmds = rig.sim.commands()
    assert cmds.index("CLEAR_FAULTS") < cmds.index("CLEAR_ERRORS")
    assert "ClearFaults requested (ClientID" in caplog.text and "jde: testing" in caplog.text
    # A latched fault (an E-stop) is refused by the PAC, and the caller sees why.
    rig.sim.set_fault("Estop active", clearable=False)
    with pytest.raises(DriverException, match="Estop active"):
        await safety.call("Action", "ClearFaults", "jde: again")
    assert rig.sim.fault == "Estop active"


async def test_contrary_motion_after_a_close_shows_at_once(make_rig):
    """Once the PAC has acknowledged a close, ShutterStatus is the PAC's
    report again, so a late duplicate OPEN (a re-send executed after the
    close) shows as opening instead of hiding behind "closing"."""
    rig = make_rig({"heartbeat_timeout": None, "open_time": 1.0, "close_time": 1.0})
    dome = rig.dome()
    await dome.call("OpenShutter")
    await until_status(dome, OPEN, 5)
    await dome.call("CloseShutter")
    await wait_until(lambda: "CLOSING" in rig.sim.shutter_states(), 1, what="closing")
    await asyncio.sleep(0.15)
    assert await dome.get("ShutterStatus") == CLOSING  # acknowledged
    rig.sim.execute("OPEN_SHUTTER_1")  # the late duplicate
    await asyncio.sleep(0.15)
    assert await dome.get("ShutterStatus") == OPENING  # within start_grace


def test_shipped_configs():
    """The heartbeat timeout is 60 s (JDE 2026-10-31); the site config pings
    four times per timeout or more; doors are not interlocked."""
    assert AqawanSim().heartbeat_timeout == 60.0
    site = json.loads((ROOT / "sites/minerva/aqawan1.json").read_text())
    scfg = SafetyConfig(**site["safety"])
    assert scfg.heartbeat_timeout == 60 and scfg.heartbeat_interval <= 15
    assert scfg.fault_action == "Faults"
    # Automatic fault clearing (JDE 2026-10-31): on, at most once an hour.
    assert scfg.fault_auto_clear and scfg.fault_auto_clear_interval == 3600
    deploy = json.loads((ROOT / "deploy/aqawan.example.json").read_text())
    assert AqawanConfig.from_dict(deploy).interlock_doors == ()


async def test_connection_is_per_client(make_rig):
    rig = make_rig({"heartbeat_timeout": None})
    await asyncio.to_thread(_per_client_checks, f"http://{rig.server.address}/api/v1/dome/0/")


def _per_client_checks(base: str) -> None:
    def call(method: str, member: str, client: int, **params: str) -> dict:
        args = {"ClientID": str(client), "ClientTransactionID": "7", **params}
        kw = {"params": args} if method == "GET" else {"data": args}
        r = httpx.request(method, base + member, trust_env=False, timeout=5, **kw)
        assert r.status_code == 200, r.text
        return r.json()

    assert call("GET", "shutterstatus", 1)["ErrorNumber"] == 0x407
    assert call("PUT", "connected", 1, Connected="True")["ErrorNumber"] == 0
    assert call("PUT", "connected", 2, Connected="True")["ErrorNumber"] == 0
    assert call("PUT", "connected", 2, Connected="False")["ErrorNumber"] == 0
    r = call("GET", "connected", 1)
    assert r["Value"] is True and r["ClientTransactionID"] == 7
    assert call("GET", "connected", 2)["Value"] is False
    assert call("GET", "shutterstatus", 1)["Value"] == CLOSED
    # Alpaca details: lower-case URLs, case-sensitive PUT names, bad values.
    bad = httpx.get(base.replace("dome", "Dome") + "name", trust_env=False, timeout=5)
    assert bad.status_code == 400
    r = httpx.put(base + "connected", data={"connected": "True"}, trust_env=False, timeout=5)
    assert r.status_code == 400
    r = httpx.put(base + "connected", data={"Connected": "yes"}, trust_env=False, timeout=5)
    assert r.status_code == 400


async def test_not_connected_is_reported(make_rig):
    rig = make_rig({"heartbeat_timeout": None})
    d = AlpacaDevice(rig.server.address, "dome")
    try:
        with pytest.raises(NotConnectedException):
            await d.get("ShutterStatus", timeout=3)
    finally:
        await d.aclose()


async def test_management_api_and_discovery(make_rig):
    rig = make_rig({"heartbeat_timeout": None}, discovery_port=0)
    await asyncio.to_thread(_management_checks, rig.server)


def _management_checks(server: AqawanServer) -> None:
    base = f"http://{server.address}/management"
    r = httpx.get(base + "/v1/configureddevices", trust_env=False, timeout=5).json()
    assert r["Value"][0]["DeviceType"] == "Dome" and r["Value"][0]["DeviceNumber"] == 0
    assert httpx.get(base + "/apiversions", trust_env=False, timeout=5).json()["Value"] == [1]
    assert server._discovery is not None
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(2)
        s.sendto(b"alpacadiscovery1", ("127.0.0.1", server._discovery.port))
        reply = json.loads(s.recv(1024))
    assert reply == {"AlpacaPort": server.server_address[1]}


def _status(**changes: str):
    pairs = dict(p.split("=", 1) for p in AqawanSim().status_text(0.0).split(", "))
    pairs.update(changes)
    return parse_status(", ".join(f"{k}={v}" for k, v in pairs.items()))


@pytest.mark.parametrize(
    "changes, sequence, failed, expected",
    [
        ({}, False, None, CLOSED),
        ({"Fault": "TRUE"}, False, None, CLOSED),  # closed wins
        ({"Shutter1": "OPEN", "Shutter2": "OPEN"}, False, None, OPEN),
        ({"Shutter1": "OPEN", "Shutter2": "OPEN", "Fault": "TRUE"}, False, None, ERROR),
        ({"Shutter1": "OPEN", "Shutter2": "OPEN", "Error": "TRUE"}, False, None, ERROR),
        ({"Shutter1": "OPENING"}, False, None, OPENING),
        ({"Shutter1": "OPEN"}, True, None, OPENING),  # between the two shutters
        ({"Shutter1": "OPEN"}, False, None, ERROR),  # half open, nothing running
        ({"Shutter1": "OPEN"}, False, "refused", ERROR),
        ({"Shutter1": "OPEN", "Shutter2": "CLOSING"}, False, None, CLOSING),
        ({"Shutter1": "CLOSING", "Fault": "TRUE"}, False, None, CLOSING),
        ({"Shutter1": "STOPPED"}, False, None, ERROR),
        ({"Shutter2": "PARTIAL"}, True, None, ERROR),
    ],
)
def test_shutter_status_aggregation(changes, sequence, failed, expected):
    assert aggregate(_status(**changes), sequence=sequence, failed=failed) == expected


# -- safety ----------------------------------------------------------------------------


def test_server_refuses_a_non_loopback_pac(tmp_path):
    sim = AqawanSim()  # not started: only for its port number default
    for allow, hardware in ((False, False), (True, False), (False, True)):
        cfg = server_config(sim, allow_hardware=allow)
        cfg.pac.host = NOT_LOOPBACK
        with pytest.raises(HardwareNotAllowed):
            AqawanServer(cfg, hardware=hardware)
    # The CLI exits non-zero before listening.
    path = tmp_path / "aqawan.json"
    path.write_text(
        json.dumps(
            {"name": "a", "open_order": [2, 1], "pac": {"host": NOT_LOOPBACK, "port": 22004}}
        )
    )
    proc = subprocess.run(
        [sys.executable, "-m", "robofast.devices.aqawan_server", "--config", str(path)],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 2 and "not loopback" in proc.stderr
    with pytest.raises(ValueError, match="unknown config keys"):
        AqawanConfig.from_dict({"allow_hardwar": True})
    # Site values have no defaults (docs/design.md 3.10).
    with pytest.raises(ValueError, match=r"missing required key\(s\) open_order"):
        AqawanConfig.from_dict({"name": "aqawan1"})


async def test_heartbeat_stop_closes(make_rig):
    # The pinger's heartbeats go HTTP -> server -> PAC every 0.2 s; under a
    # loaded CI runner (xdist, slow cores) one round trip took over the 1 s
    # timeout this test used, the PAC closed while it was still pinging, and
    # a later check failed (master CI flake). 3 s leaves room; the timing is
    # measured from the PAC's own deadline, not from when the pinger stopped.
    hb = 3.0
    rig = make_rig({"heartbeat_timeout": hb})
    dome = rig.dome()
    await dome.call("Action", "Heartbeat", "")
    await dome.call("OpenShutter")
    pinger_stop = asyncio.Event()

    async def pinger() -> None:
        while not pinger_stop.is_set():
            await dome.call("Action", "Heartbeat", "")
            await asyncio.sleep(0.2)

    task = asyncio.create_task(pinger())
    await until_status(dome, OPEN, 5)
    pinger_stop.set()
    await task
    assert rig.sim.watchdog_trips == 0, "the PAC timed out while the heartbeats were coming"
    deadline = rig.sim._hb_deadline  # the last heartbeat + hb (the sim's monotonic clock)
    assert deadline is not None
    await wait_until(
        rig.sim.closed, deadline - time.monotonic() + 2 * TRAVEL + 2.0, what="PAC closes itself"
    )
    assert rig.sim.watchdog_trips == 1
    # It closed by itself, after the timeout: both shutters' travel after the deadline.
    assert time.monotonic() >= deadline + 2 * TRAVEL - 0.05
    assert await dome.get("ShutterStatus") == CLOSED
    with pytest.raises(DriverException, match="Heartbeat timer expired"):
        await dome.call("OpenShutter")


SUP_SAFETY = {
    **FAST_SAFETY,
    "dome_timeout": 4.0,
    "shutter_timeout": 10.0,
    "heartbeat_interval": 0.2,
    "heartbeat_timeout": 1.5,  # the shortest PAC timeout used below
    "heartbeat_max_loop_age": 1.0,
}


async def test_supervisor_closes_on_unsafe_weather(make_rig):
    rig = make_rig({"heartbeat_timeout": 2.0}, open_order=[2, 1])
    tl = Timeline()
    weather = FakeWeather(safe=True)
    sm = DeviceOwner("safetymonitor", lambda: FakeSafetyMonitor(weather), tl, default_timeout=0.5)
    dome = alpaca_owner(
        "dome",
        "dome",
        rig.server.address,
        tl,
        default_timeout=4.0,
        privileged_members=ENCLOSURE_MEMBERS,
    )
    rig.owners.append(dome)
    sup = SafetySupervisor(
        "safety",
        dome=dome,
        safety_monitor=sm,
        heartbeat=dome,
        timeline=tl,
        config=SafetyConfig(**SUP_SAFETY),
    )
    run = asyncio.create_task(sup.run())
    try:
        lease = await asyncio.wait_for(sup.request_open("tester"), 10)

        async def renew() -> None:
            while True:
                lease.renew()
                await asyncio.sleep(0.2)

        renewer = asyncio.create_task(renew())
        await asyncio.wait_for(lease.wait_open(), 15)
        assert rig.sim.open()
        weather.set_safe(False)
        t0 = time.monotonic()
        await wait_until(rig.sim.closed, 5, what="closed on bad weather")
        dt = time.monotonic() - t0
        renewer.cancel()
        assert rig.sim.watchdog_trips == 0  # the supervisor closed it, not the PAC
        assert "CLOSE_SEQUENTIAL" in rig.sim.commands()
        assert lease.revoked.is_set()
        print(f"unsafe weather: Aqawan sim closed {dt:.2f} s later")
    finally:
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)


@dataclass
class SupRig:
    sup: SafetySupervisor
    run: asyncio.Task
    timeline: Timeline

    async def stop(self) -> None:
        self.run.cancel()
        await asyncio.gather(self.run, return_exceptions=True)


def start_supervisor(rig: Rig, modes: dict | None = None, **safety) -> SupRig:
    tl = Timeline()
    weather = FakeWeather(safe=True)
    sm = DeviceOwner("safetymonitor", lambda: FakeSafetyMonitor(weather), tl, default_timeout=0.5)
    dome = alpaca_owner(
        "dome",
        "dome",
        rig.server.address,
        tl,
        default_timeout=4.0,
        privileged_members=ENCLOSURE_MEMBERS,
    )
    rig.owners.append(dome)
    sup = SafetySupervisor(
        "safety",
        dome=dome,
        safety_monitor=sm,
        heartbeat=dome,
        timeline=tl,
        config=SafetyConfig(**{**SUP_SAFETY, "fault_action": "Faults", **safety}),
        modes=None if modes is None else modes_from_config(modes, fault_action=True),
    )
    return SupRig(sup, asyncio.create_task(sup.run()), tl)


def close_commands(sim: AqawanSim) -> int:
    return sum(c.startswith("CLOSE") for c in sim.commands())


async def test_supervisor_open_and_fault_alarms_and_closes(make_rig):
    rig = make_rig({"heartbeat_timeout": 2.0})
    s = start_supervisor(rig)
    try:
        lease = await asyncio.wait_for(s.sup.request_open("tester"), 10)

        async def renew() -> None:
            while True:
                lease.renew()
                await asyncio.sleep(0.2)

        renewer = asyncio.create_task(renew())
        await asyncio.wait_for(lease.wait_open(), 15)
        assert s.sup.fault is None and rig.sim.open()
        # A fault that still lets the PAC close: the weather is fine and the
        # lease is renewed, yet the supervisor closes.
        rig.sim.set_fault("Motor overload", blocks_motion=False)
        dt = await wait_until(rig.sim.closed, 5, what="closed on a fault")
        renewer.cancel()
        assert lease.revoked.is_set() and "Fault" in (lease.revoke_reason or "")
        assert any(a.startswith("enclosure reports Fault") for a in s.sup.alarms)
        assert any("FAULT WITH ENCLOSURE NOT CLOSED" in a for a in s.sup.alarms)
        await wait_until(lambda: "Motor overload" in (s.sup.fault or ""), 2, what="fault text")
        assert rig.sim.watchdog_trips == 0
        print(f"open and fault: Aqawan sim closed {dt:.2f} s later")
        # Closed and still faulted: nothing reopens, and the close is not re-sent.
        closes = close_commands(rig.sim)
        await asyncio.sleep(1.0)
        assert rig.sim.closed() and close_commands(rig.sim) == closes
        assert not s.sup.open_allowed()
        # An operator clears it (the enclosure is closed); opening is allowed again.
        assert "Success=TRUE" in await s.sup.clear_faults("jde", "tested the motor")
        await wait_until(lambda: s.sup.fault is None, 3, what="fault cleared")
        assert s.timeline.events("faults_cleared") and s.timeline.events("enclosure_fault_cleared")
        lease.release()
        await wait_until(s.sup.open_allowed, 3, what="open allowed")
    finally:
        await s.stop()


async def test_pac_readings_ride_on_the_fault_channel(make_rig):
    """The PAC's temperatures, humidity, doors and flags reach the
    supervisor's GET /status (``pac``) and the sequencer's registry
    (``enclosure.*``) from the STATUS the fault channel reads anyway: the
    PAC gets no extra request for them."""
    rig = make_rig({"heartbeat_timeout": 2.0})
    rig.sim.doors["EntryDoor2"] = "OPEN"
    f = json.loads(await rig.dome().call("Action", "Faults", ""))
    assert f["pac"] == {
        "temperatures": {
            "panel_exhaust": 21.5,
            "encl": 12.0,
            "encl_exhaust": 12.5,
            "encl_intake": 11.5,
        },
        "humidity": 35.0,
        "doors": {"entry1": "CLOSED", "entry2": "OPEN", "panel": "CLOSED"},
        "fault": False,
        "error": False,
        "op_mode": "AUTO",
        "lights_on": rig.sim.lights_on,
        "age": f["pac"]["age"],
    }
    assert 0 <= f["pac"]["age"] < 1.0
    s = start_supervisor(rig)
    server = SupervisorServer(s.sup)
    try:
        await wait_until(lambda: s.sup.status()["pac"] is not None, 3, what="pac in status")
        code, body = await server._respond("GET", "/status", b"")
        assert code == 200
        pac = body["pac"]
        assert pac["temperatures"]["encl_intake"] == 11.5 and pac["humidity"] == 35.0
        assert pac["doors"]["entry2"] == "OPEN" and pac["op_mode"] == "AUTO"
        assert 0 <= pac["age"] < 2.0
        reg = ValueRegistry()
        await Telemetry(reg, supervisor=s.sup).poll_enclosure()  # no device read of its own
        assert reg.get("enclosure.temp.encl").value == 12.0
        assert reg.get("enclosure.door.entry2").value == "OPEN"
        assert reg.get("enclosure.humidity").value == 35.0
        assert reg.get("enclosure.op_mode").value == "AUTO"
        assert reg.get("enclosure.fault").value is False
    finally:
        await s.stop()


async def test_supervisor_fault_while_closed_only_alarms(make_rig):
    rig = make_rig({"heartbeat_timeout": 2.0})
    rig.sim.set_fault("Estop active", clearable=False)
    s = start_supervisor(rig)
    server = SupervisorServer(s.sup)
    try:
        await wait_until(lambda: (s.sup.fault or "").startswith("enclosure reports"), 3)
        await asyncio.sleep(1.0)  # many enclosure passes
        fault_alarms = [a for a in s.sup.alarms if a.startswith("enclosure reports Fault")]
        assert len(fault_alarms) == 1, s.sup.alarms  # once, not every poll
        # An E-stop: one alarm (it is never cleared automatically), but with
        # the roof closed it pages nobody (JDE 12-11): not in critical().
        assert sum(a.startswith("E-STOP") for a in s.sup.alarms) == 1
        assert s.sup._estop and s.sup.critical() == []
        assert not any("NOT CLOSED" in a for a in s.sup.alarms)
        assert close_commands(rig.sim) == 0 and rig.sim.closed()
        assert s.sup.status()["fault"] == s.sup.fault and not s.sup.open_allowed()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(s.sup.request_open("tester"), 0.5)
        # The operator API: a name is required; a refusal is a 409.
        code, body = await server._respond(
            "POST", "/faults/clear", b'{"operator": " ", "reason": "x"}'
        )
        assert code == 400
        req = json.dumps({"operator": "jde", "reason": "e-stop reset"}).encode()
        code, body = await server._respond("POST", "/faults/clear", req)
        assert code == 409 and "Estop active" in body["error"]
        rig.sim.fault_clearable = True
        code, body = await server._respond("POST", "/faults/clear", req)
        assert code == 200 and "Success=TRUE" in body["reply"]
        await wait_until(lambda: s.sup.fault is None, 3, what="fault cleared")
    finally:
        await s.stop()


async def test_supervisor_unreadable_faults_count_as_a_fault(make_rig):
    rig = make_rig({"heartbeat_timeout": 2.0})
    s = start_supervisor(rig, fault_action="NoSuchAction", fault_unreadable_grace=0.5)
    try:
        await wait_until(lambda: (s.sup.fault or "").startswith("cannot read"), 3)
        await asyncio.sleep(0.5)
        assert sum("cannot read enclosure faults" in a for a in s.sup.alarms) == 1
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(s.sup.request_open("tester"), 0.5)
        assert not any(c.startswith("OPEN") for c in rig.sim.commands())
    finally:
        await s.stop()


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGSTOP], ids=["killed", "hung"])
async def test_supervisor_dies_aqawan_closes_itself(make_rig, tmp_path, sig):
    hb = 1.5
    rig = make_rig({"heartbeat_timeout": hb})
    weather = FakeWeather(safe=True)
    tel, cam = FakeTelescope(), FakeCamera()
    fakes = FakeAlpacaServer(
        {
            "safetymonitor": FakeSafetyMonitor(weather),
            "observingconditions": FakeObservingConditions(weather),
        }
    ).start()
    sup: Service | None = None
    remote: RemoteSupervisor | None = None
    seq_task: asyncio.Task | None = None
    try:
        sup = SupervisorProcess(
            {
                "listen": "127.0.0.1:0",
                "devices": {
                    "dome": rig.server.address,
                    "safetymonitor": fakes.address,
                    "observingconditions": fakes.address,
                },
                "safety": SUP_SAFETY,
            },
            Path(tmp_path),
        )
        tl = Timeline()
        remote = RemoteSupervisor(sup.url, **FAST_REMOTE)
        seq = Sequencer(
            "seq",
            supervisor=remote,
            telescope=DeviceOwner("telescope", lambda: tel, tl, default_timeout=0.5),
            camera=DeviceOwner("camera", lambda: cam, tl, default_timeout=0.5),
            plan=lambda: Observation("target", exptime=30.0, count=1000),
            timeline=tl,
            config=SequencerConfig(**FAST_SEQ),
        )
        seq_task = asyncio.create_task(seq.run())
        await wait_until(lambda: rig.sim.open() and cam.CameraState == 2, 20, what="observing")
        t0 = time.monotonic()
        os.kill(sup.pid, sig)
        dt = await wait_until(rig.sim.closed, hb + 2 * TRAVEL + 2.0, what="PAC closes itself")
        assert rig.sim.watchdog_trips == 1
        print(f"supervisor {signal.Signals(sig).name}: Aqawan sim closed itself {dt:.2f} s later")
        assert time.monotonic() - t0 < hb + 2 * TRAVEL + 2.0
    finally:
        if seq_task is not None:
            seq_task.cancel()
            await asyncio.gather(seq_task, return_exceptions=True)
        if remote is not None:
            await remote.aclose()
        if sup is not None:
            sup.stop()
        fakes.stop()


# -- automatic fault clearing (JDE 2026-10-31) ----------------------------------------

AUTO = {"fault_auto_clear": True, "fault_auto_clear_interval": 60.0, "fault_auto_clear_settle": 0.5}


def clears(sim: AqawanSim) -> int:
    return sim.commands().count("CLEAR_FAULTS")


@pytest.mark.parametrize(
    "text, estop",
    [
        ("Estop active", True),
        ("E-STOP pressed", True),
        ("emergency stop", True),
        ("Fault: e_stop", True),
        ("Motor overload", False),
        ("Shutter close stopped", False),
        (None, False),
    ],
)
def test_mentions_estop(text, estop):
    assert mentions_estop(text) is estop


def test_auto_clear_needs_the_fault_channel():
    with pytest.raises(ValueError, match="fault_auto_clear needs fault_action"):
        SafetyConfig(fault_auto_clear=True)


async def test_auto_clear_once_closed_then_a_recurrence_needs_an_operator(make_rig):
    rig = make_rig({"heartbeat_timeout": 2.0})
    rig.sim.set_fault("Motor overload")
    s = start_supervisor(rig, **AUTO)
    try:
        # Closed and faulted: cleared automatically, with an alarm.
        await wait_until(lambda: rig.sim.fault is None, 5, what="automatic clear")
        await wait_until(lambda: s.sup.fault is None, 3, what="fault gone")
        assert clears(rig.sim) == 1
        assert any(a.startswith("automatic fault clear #1") for a in s.sup.alarms)
        assert s.timeline.events("fault_auto_clear")
        assert s.sup.critical() == [] and s.sup.status()["fault_auto_clear"]["clears"] == 1
        # It recurs within the interval: no second clear; a critical alarm,
        # kept out of critical() while the roof is closed (JDE 12-11).
        rig.sim.set_fault("Motor overload")
        await wait_until(lambda: s.sup._auto_clear_stopped, 5, what="automatic clearing stopped")
        stopped = s.sup._auto_clear_stopped
        assert "is back" in stopped and "operator" in stopped and s.sup.critical() == []
        assert s.timeline.events("fault_auto_clear_stopped")
        alarm = next(e for e in s.timeline.events("alarm") if "stopped" in e.detail["msg"])
        assert alarm.detail["level"] == "critical"
        await asyncio.sleep(1.0)  # many passes
        assert clears(rig.sim) == 1 and rig.sim.fault == "Motor overload"
        assert not s.sup.open_allowed()
        # The console's view: a critical supervisor alarm.
        assert s.sup.status()["critical"] == s.sup.critical()
        # An operator clears; automatic clearing starts again.
        await s.sup.clear_faults("jde", "checked the motor")
        await wait_until(lambda: s.sup.fault is None, 3, what="operator clear")
        assert s.sup._auto_clear_stopped is None
        rig.sim.set_fault("Motor overload")
        await wait_until(lambda: clears(rig.sim) == 3, 5, what="automatic clear #2")
        assert any(a.startswith("automatic fault clear #2") for a in s.sup.alarms)
    finally:
        await s.stop()


async def test_auto_clear_never_clears_an_estop(make_rig):
    rig = make_rig({"heartbeat_timeout": 2.0})
    rig.sim.set_fault("Estop active")  # clearable, even: still not auto-cleared
    s = start_supervisor(rig, **AUTO)
    try:
        await wait_until(lambda: s.sup.critical(), 5, what="E-stop alarm")
        assert s.sup.critical()[0].startswith("E-STOP reported by the enclosure")
        await asyncio.sleep(1.0)
        assert clears(rig.sim) == 0 and rig.sim.fault == "Estop active"
        assert sum(a.startswith("E-STOP") for a in s.sup.alarms) == 1  # once
        assert not s.timeline.events("fault_auto_clear")
        # The server refuses an automatic clear of an E-stop by itself, too.
        dome = rig.dome()
        with pytest.raises(InvalidOperationException, match="E-stop"):
            await dome.call("Action", "ClearFaults", f"{AUTO_CLEAR_PREFIX} test")
        assert clears(rig.sim) == 0
        # An operator resets it.
        await s.sup.clear_faults("jde", "E-stop reset at the enclosure")
        await wait_until(lambda: not s.sup.critical(), 3, what="E-stop gone")
    finally:
        await s.stop()


async def test_auto_clear_waits_for_the_enclosure_to_close(make_rig):
    rig = make_rig({"heartbeat_timeout": 2.0})
    s = start_supervisor(rig, **AUTO)
    try:
        lease = await asyncio.wait_for(s.sup.request_open("tester"), 10)

        async def renew() -> None:
            while True:
                lease.renew()
                await asyncio.sleep(0.2)

        renewer = asyncio.create_task(renew())
        await asyncio.wait_for(lease.wait_open(), 15)
        rig.sim.set_fault("Motor overload", blocks_motion=False)  # open and fault
        await wait_until(lambda: clears(rig.sim) == 1, 10, what="automatic clear")
        renewer.cancel()
        cmds = rig.sim.commands()
        # The close was commanded, and finished, before the clear.
        assert any(c.startswith("CLOSE") for c in cmds[: cmds.index("CLEAR_FAULTS")])
        closed_at = max(t for t, c in rig.sim.log if c.startswith("CLOSE"))
        cleared_at = rig.opened_at("CLEAR_FAULTS")
        assert cleared_at - closed_at >= TRAVEL * 0.9
        assert any("FAULT WITH ENCLOSURE NOT CLOSED" in a for a in s.sup.alarms)
        lease.release()
    finally:
        await s.stop()


async def test_auto_clear_leaves_an_emergency_close_latch(make_rig):
    """An emergency close (an operator's) is latched as a fault: only an
    operator releases it, so it is never cleared automatically."""
    rig = make_rig({"heartbeat_timeout": 2.0}, emergency_close={"token_sha256": ["0" * 64]})
    gate = rig.server.aqawan.gate
    assert gate is not None
    gate.latched = {"time": None, "operator": "alice", "reason": "smoke", "ok": True}
    s = start_supervisor(rig, **AUTO)
    try:
        await wait_until(lambda: s.sup.fault is not None, 3, what="latched fault")
        await asyncio.sleep(1.0)
        assert clears(rig.sim) == 0 and gate.latched is not None
        assert not s.timeline.events("fault_auto_clear")
        dome = rig.dome()
        with pytest.raises(InvalidOperationException, match="latch"):
            await dome.call("Action", "ClearFaults", f"{AUTO_CLEAR_PREFIX} test")
        assert gate.latched is not None
    finally:
        await s.stop()


# -- non-critical errors (MINERVA Aqawan 2, 2026-12-07) --------------------------------

#: Aqawan 2's GET_ERRORS reply, verbatim (2026-12-05), garbled time and all.
AQAWAN2_ERRORS = (
    "Success=TRUE 2026/12/05,15:43:22, DUPS_TVS 2026/11/25,21:21:3521:21:35,"
    " SmokeAlarmPower 2026/11/25,21:21:35, PanelFansUnderSpd 2026/11/25,21:21:55,"
    " PanelFansUnderSpd 2026/11/25,21:22:05, PanelFansUnderSpd 2026/12/02,21:21:27"
)
BROKEN = ["SmokeAlarmPower", "PanelFansUnderSpd", "DUPS_TVS"]
#: Fast re-reads of the GET_ERRORS text for these tests.
NONCRITICAL = dict(noncritical_errors=BROKEN, errors_refresh=0.2, errors_max_age=2.0)


@pytest.mark.parametrize(
    "text, names",
    [
        (AQAWAN2_ERRORS, ("DUPS_TVS", "SmokeAlarmPower", "PanelFansUnderSpd")),
        ("Success=TRUE, SmokeAlarmPower 2026/11/25,21:21:35", ("SmokeAlarmPower",)),
        ("Success=TRUE\nDUPS_TVS 2026/11/25,21:21:35\n", ("DUPS_TVS",)),
        # Two replies glued together (Aqawan 1, 2026-12-11 01:31 MST: read as
        # critical, the shutter as ERROR, the roof closed for 30 min).
        (
            "Success=TRUE 2026/12/11,06:27:23, SmokeAlarmPower 2026/12/08,11:35:59Success=TRUE"
            " 2026/12/11,06:27:24, SmokeAlarmPower 2026/12/08,11:35:59",
            ("SmokeAlarmPower",),
        ),
        ("Success=TRUE, DUPS_TVS 2026/11/25,21:21:35Success=FALSE, Unknown command", None),
        (None, None),
        ("", None),
        ("Success=TRUE 2026/12/05,15:43:22", None),  # Error set, but nothing named
        ("Success=FALSE, Unknown command", None),
        ("Errors=Motor overload", None),  # not the real PAC's format
        ("Success=TRUE, Smoke alarm power lost!", None),
        ("Success=TRUE, DUPS_TVS=1 2026/11/25,21:21:35", None),
        ("garbage", None),
    ],
)
def test_parse_error_names(text, names):
    assert parse_error_names(text) == names


@pytest.mark.parametrize(
    "bad, match",
    [
        ({"noncritical_errors": "SmokeAlarmPower"}, "list"),
        ({"noncritical_errors": ["Smoke Alarm"]}, "not a PAC error name"),
        ({"noncritical_errors": ["EstopActive"]}, "E-stop"),
        ({"errors_refresh": 60.0, "errors_max_age": 30.0}, "errors_refresh"),
    ],
)
def test_noncritical_errors_config_is_checked(bad, match):
    base = {"name": "x", "open_order": [1, 2]}
    with pytest.raises(ValueError, match=match):
        AqawanConfig.from_dict({**base, **bad})
    cfg = AqawanConfig.from_dict({**base, "noncritical_errors": BROKEN})
    assert cfg.noncritical_errors == tuple(BROKEN)
    assert AqawanConfig.from_dict(base).noncritical_errors == ()


def test_aggregate_with_a_noncritical_error():
    open_error = _status(Shutter1="OPEN", Shutter2="OPEN", Error="TRUE")
    assert aggregate(open_error, sequence=False, failed=None) == ERROR
    assert aggregate(open_error, sequence=False, failed=None, errors_ok=True) == OPEN
    # A Fault is never ignorable, nor a failed sequence.
    both = _status(Shutter1="OPEN", Shutter2="OPEN", Error="TRUE", Fault="TRUE")
    assert aggregate(both, sequence=False, failed=None, errors_ok=True) == ERROR
    assert aggregate(open_error, sequence=False, failed="x", errors_ok=True) == ERROR


def test_simulator_lists_errors_like_the_real_pac():
    sim = AqawanSim()
    sim.set_errors(["DUPS_TVS", "SmokeAlarmPower"])
    assert "Error=TRUE" in sim.status_text(0.0)
    assert parse_error_names(sim.execute("GET_ERRORS")) == ("DUPS_TVS", "SmokeAlarmPower")
    assert sim.execute("CLEAR_ERRORS").startswith("Success=FALSE, errors still present")
    assert sim.errors  # not clearable
    sim.set_errors(["DUPS_TVS"], clearable=True)
    assert sim.execute("CLEAR_ERRORS") == "Success=TRUE" and not sim.errors
    assert "Error=FALSE" in sim.status_text(0.0)


async def test_open_with_only_noncritical_errors(make_rig):
    rig = make_rig({"heartbeat_timeout": None}, **NONCRITICAL)
    rig.sim.set_errors(["DUPS_TVS", "SmokeAlarmPower", "PanelFansUnderSpd"])
    dome = rig.dome()
    await dome.call("OpenShutter")
    await until_status(dome, OPEN, 5)
    f = json.loads(await dome.call("Action", "Faults", ""))
    assert f["fault"] is False and f["error"] is True and f["errors_noncritical"] is True
    assert f["error_names"] == ["DUPS_TVS", "SmokeAlarmPower", "PanelFansUnderSpd"]
    assert f["estop"] is False
    # Open, and it stays open (not shutterError) across re-reads of the text.
    for _ in range(10):
        assert await dome.get("ShutterStatus") == OPEN
        await asyncio.sleep(0.1)
    assert rig.sim.commands().count("GET_ERRORS") >= 2  # re-read while it lasts
    # A new error, not listed, appears while open: shutterError, as without the key.
    rig.sim.set_errors(["DUPS_TVS", "SmokeAlarmPower", "MotorOverCurrent"])
    await until_status(dome, ERROR, 2)
    f = json.loads(await dome.call("Action", "Faults", ""))
    assert f["errors_noncritical"] is False and "MotorOverCurrent" in f["error_names"]
    await dome.call("CloseShutter")
    await until_status(dome, CLOSED, 5)
    with pytest.raises(InvalidOperationException, match="Error=True"):
        await dome.call("OpenShutter")
    # A Fault is never ignorable, whatever the errors.
    rig.sim.set_errors(["SmokeAlarmPower"])
    rig.sim.set_fault("Motor overload", blocks_motion=False)
    await asyncio.sleep(0.3)
    with pytest.raises(InvalidOperationException, match="Fault=True"):
        await dome.call("OpenShutter")


async def test_open_refused_with_an_unlisted_error(make_rig):
    rig = make_rig({"heartbeat_timeout": None}, **NONCRITICAL)
    rig.sim.set_errors(["SmokeAlarmPower", "EnclTempHigh"])
    dome = rig.dome()
    with pytest.raises(InvalidOperationException, match="Error=True"):
        await dome.call("OpenShutter")
    assert not any(c.startswith("OPEN") for c in rig.sim.commands())


async def test_open_refused_when_the_error_text_is_unavailable(make_rig):
    rig = make_rig({"heartbeat_timeout": None}, **NONCRITICAL)
    pac = rig.server.aqawan.pac
    command = pac.command

    async def no_errors(name, **kw):
        if name == "GET_ERRORS":
            raise PACError("PAC GET_ERRORS: no complete reply")
        return await command(name, **kw)

    pac.command = no_errors
    rig.sim.set_errors(["SmokeAlarmPower"])
    dome = rig.dome()
    with pytest.raises(InvalidOperationException, match="Error=True"):
        await dome.call("OpenShutter")
    f = json.loads(await dome.call("Action", "Faults", ""))
    assert f["error"] is True and f["errors_noncritical"] is False and f["errors"] is None
    # Unparseable text (not the real PAC's format): critical too.
    pac.command = command
    rig.sim.set_errors([])
    rig.sim.set_error("Smoke alarm power lost!")
    await asyncio.sleep(0.3)
    with pytest.raises(InvalidOperationException, match="Error=True"):
        await dome.call("OpenShutter")


async def test_stale_error_text_is_critical(make_rig):
    rig = make_rig({"heartbeat_timeout": None}, **NONCRITICAL)
    rig.sim.set_errors(["SmokeAlarmPower"])
    dome = rig.dome()
    await dome.call("OpenShutter")
    await until_status(dome, OPEN, 5)
    pac = rig.server.aqawan.pac
    command = pac.command

    async def no_errors(name, **kw):
        if name == "GET_ERRORS":
            raise PACError("PAC GET_ERRORS: no complete reply")
        return await command(name, **kw)

    pac.command = no_errors  # the text is never re-read: it goes stale
    assert await dome.get("ShutterStatus") == OPEN
    await until_status(dome, ERROR, NONCRITICAL["errors_max_age"] + 2)
    pac.command = command
    await until_status(dome, OPEN, 2)  # read again: non-critical again


async def test_without_the_key_every_error_is_critical(make_rig):
    rig = make_rig({"heartbeat_timeout": None})
    dome = rig.dome()
    await dome.call("OpenShutter")
    await until_status(dome, OPEN, 5)
    rig.sim.set_errors(["SmokeAlarmPower"])
    await until_status(dome, ERROR, 2)
    f = json.loads(await dome.call("Action", "Faults", ""))
    assert "errors_noncritical" not in f and "error_names" not in f
    await dome.call("CloseShutter")
    await until_status(dome, CLOSED, 5)
    with pytest.raises(InvalidOperationException, match="Error=True"):
        await dome.call("OpenShutter")


async def test_clear_faults_with_noncritical_errors_left(make_rig):
    """CLEAR_ERRORS is refused while the broken sensors' errors are present
    (Aqawan 2, 2026-12-07); clearing a real fault must still work."""
    rig = make_rig({"heartbeat_timeout": None}, **NONCRITICAL)
    rig.sim.set_errors(["DUPS_TVS", "SmokeAlarmPower"])
    rig.sim.set_fault("Motor overload")
    dome = rig.dome()
    await asyncio.sleep(0.3)
    reply = await dome.call("Action", "ClearFaults", "jde: test")
    assert "errors still present" in reply and "non-critical" in reply
    assert rig.sim.fault is None and rig.sim.errors
    # Without the key, the refused CLEAR_ERRORS fails the clear (as before).
    rig2 = make_rig({"heartbeat_timeout": None})
    rig2.sim.set_errors(["SmokeAlarmPower"])
    with pytest.raises(DriverException, match="errors still present"):
        await rig2.dome().call("Action", "ClearFaults", "jde: test")


async def test_supervisor_operates_under_noncritical_errors(make_rig):
    rig = make_rig({"heartbeat_timeout": 2.0}, **NONCRITICAL)
    rig.sim.set_errors(["DUPS_TVS", "SmokeAlarmPower", "PanelFansUnderSpd"])
    s = start_supervisor(rig)
    try:
        lease = await asyncio.wait_for(s.sup.request_open("tester"), 10)

        async def renew() -> None:
            while True:
                lease.renew()
                await asyncio.sleep(0.2)

        renewer = asyncio.create_task(renew())
        await asyncio.wait_for(lease.wait_open(), 15)
        assert rig.sim.open() and s.sup.fault is None
        status = s.sup.status()
        assert "SmokeAlarmPower" in (status["enclosure_errors_noncritical"] or "")
        assert s.timeline.events("enclosure_errors_noncritical")
        await asyncio.sleep(1.5)  # it stays open
        assert rig.sim.open() and not lease.revoked.is_set() and s.sup.fault is None
        assert not any("Error" in a for a in s.sup.alarms)
        # A new, unlisted error while open: a fault, and the supervisor closes.
        rig.sim.set_errors(["SmokeAlarmPower", "MotorOverCurrent"])
        await wait_until(rig.sim.closed, 8, what="closed on a critical error")
        renewer.cancel()
        assert lease.revoked.is_set()
        assert "MotorOverCurrent" in (s.sup.fault or "")
        assert s.sup.status()["enclosure_errors_noncritical"] is None
    finally:
        await s.stop()


# -- the routine CLEAR_FAULTS (legacy domeControl.py) ---------------------------------
#
# MINERVA Aqawan 1, 2026-12-05 to 12-08: an E-stop latched in the PAC; the
# physical E-stop was reset on 12-07, but the PAC kept reporting the latched
# "Estop" fault until a CLEAR_FAULTS was sent by hand on 12-08 (it cleared at
# once and did not re-latch). Legacy MINERVA sent CLEAR_FAULTS on every pass
# of its 14 s dome loop, so the latch would have gone within one pass; the
# supervisor treated it as a fault for days. JDE 2026-12-08: match legacy.

ROUTINE = {"clear_faults_interval": 0.3}
#: Commands the routine clear must never cause: anything that moves the roof,
#: resets the PAC, or clears errors (CLEAR_ERRORS is ClearFaults' only).
NEVER_ROUTINE = ("OPEN", "CLOSE", "STOP", "RESET_PAC", "CLEAR_ERRORS")


def routine_log(caplog, text: str) -> int:
    return sum(text in r.getMessage() for r in caplog.records)


def test_routine_clear_config():
    base = {"name": "a", "open_order": [1, 2]}
    assert AqawanConfig.from_dict(base).clear_faults_interval == 14.0  # legacy's loop
    assert AqawanConfig.from_dict(base).routine_clear
    assert not AqawanConfig.from_dict({**base, "clear_faults_interval": None}).routine_clear
    assert not AqawanConfig.from_dict({**base, "read_only": True}).routine_clear
    for bad in (0, -1):
        with pytest.raises(ValueError, match="clear_faults_interval"):
            AqawanConfig.from_dict({**base, "clear_faults_interval": bad})


def test_simulator_latched_fault_clears_a_persisting_one_does_not():
    sim = AqawanSim()
    sim.set_fault("Estop")  # released, still latched
    assert sim.execute("CLEAR_FAULTS") == "Success=TRUE" and sim.fault is None
    sim.set_fault("Estop active", clearable=False)  # still pressed
    assert sim.execute("CLEAR_FAULTS") == "Success=FALSE, Estop active"
    assert "Fault=TRUE" in sim.execute("STATUS")
    sim.set_fault("Estop active", clearable=False, clear_reply="accept")
    assert sim.execute("CLEAR_FAULTS") == "Success=TRUE"
    assert "Fault=TRUE" in sim.execute("STATUS") and sim.fault == "Estop active"
    sim.fault_clearable = True  # released
    assert sim.execute("CLEAR_FAULTS") == "Success=TRUE" and sim.fault is None


async def test_routine_clear_clears_a_stale_estop_latch(make_rig, caplog):
    caplog.set_level("INFO", logger="robofast.devices.aqawan_server")
    rig = make_rig({"heartbeat_timeout": None}, **ROUTINE)
    dome = rig.dome()
    # The E-stop was released; the PAC kept the latch. It latches just after
    # a STATUS that showed no fault, while that reading is still in the
    # server's status cache (CI 2026-12-14: a routine clear that judged
    # "before" from the cache cleared the latch uncounted and unlogged; it
    # now reads STATUS fresh before clearing).
    # It latches after the STATUS that ends a routine clear (the one after
    # its CLEAR_FAULTS), so that reading sits in the cache until the next pass.
    execute, armed, last = rig.sim.execute, [True], [""]

    def latch_on_status(command: str) -> str:
        reply = execute(command)
        if armed[0] and command.startswith("STATUS") and last[0].startswith("CLEAR_FAULTS"):
            armed[0] = False
            rig.sim.set_fault("Estop")
        last[0] = command
        return reply

    rig.sim.execute = latch_on_status
    await wait_until(lambda: not armed[0] and rig.sim.fault is None, 3, what="latch cleared")
    await asyncio.sleep(0.8)  # more periods: nothing more to clear, nothing logged
    f = json.loads(await dome.call("Action", "Faults", ""))
    assert f["fault"] is False and f["estop"] is False
    rc = f["routine_clear"]
    assert rc["cleared"] == 1 and "Estop" in rc["last_cleared"] and rc["persisting"] is None
    assert rc["interval"] == 0.3 and rc["last_cleared_at"]
    assert routine_log(caplog, "routine CLEAR_FAULTS cleared") == 1
    assert rig.sim.commands().count("CLEAR_FAULTS") >= 3
    assert not [c for c in rig.sim.commands() if c.startswith(NEVER_ROUTINE)]
    # Nobody stepped in, and the enclosure opens.
    await dome.call("OpenShutter")
    await until_status(dome, OPEN, 5)


@pytest.mark.parametrize("clear_reply", ["refuse", "accept"])
async def test_routine_clear_leaves_a_persisting_estop_critical(make_rig, caplog, clear_reply):
    caplog.set_level("INFO", logger="robofast.devices.aqawan_server")
    rig = make_rig({"heartbeat_timeout": None}, **ROUTINE)
    dome = rig.dome()
    rig.sim.set_fault("Estop active", clearable=False, clear_reply=clear_reply)
    await wait_until(
        lambda: rig.sim.commands().count("CLEAR_FAULTS") >= 5, 5, what="routine clears"
    )
    f = await faults_text(dome)
    assert f["fault"] is True and f["estop"] is True and rig.sim.fault == "Estop active"
    assert f["routine_clear"]["persisting"] and f["routine_clear"]["cleared"] == 0
    assert routine_log(caplog, "persists after routine CLEAR_FAULTS") == 1  # once
    assert "E-STOP is still engaged" in caplog.text
    with pytest.raises(InvalidOperationException, match="Fault"):
        await dome.call("OpenShutter")
    assert not [c for c in rig.sim.commands() if c.startswith(NEVER_ROUTINE)]
    # Nothing else may reset it automatically.
    with pytest.raises(InvalidOperationException, match="E-stop"):
        await dome.call("Action", "ClearFaults", f"{AUTO_CLEAR_PREFIX} test")
    # Released at the enclosure: the next routine clear clears the latch.
    rig.sim.fault_clearable = True
    await wait_until(lambda: rig.sim.fault is None, 3, what="latch cleared")
    await asyncio.sleep(0.4)
    f = json.loads(await dome.call("Action", "Faults", ""))
    assert f["fault"] is False and f["routine_clear"]["persisting"] is None
    assert f["routine_clear"]["cleared"] == 1
    assert routine_log(caplog, "no longer persists") == 1


async def test_a_persisting_fault_is_held_while_status_drops_the_flag():
    """A PAC that answers Success=TRUE and re-latches a moment later may show
    Fault=FALSE in between: the fault channel keeps the fault (legacy judged
    by the reply) until a routine clear leaves none."""
    sim = AqawanSim()
    aq = Aqawan(
        InProcessPAC(sim),  # type: ignore[arg-type]
        AqawanConfig.from_dict({"name": "a", "open_order": [1, 2], "status_max_age": 0}),
    )
    sim.set_fault("Estop active", clearable=False)
    await aq.routine_clear()
    sim.fault = None  # STATUS between the clear and the re-latch
    f = await aq.faults()
    assert f["fault"] is True and f["estop"] is True and "Estop active" in f["faults"]
    await aq.routine_clear()  # left no fault: no longer persisting
    f = await aq.faults()
    assert f["fault"] is False and f["routine_clear"]["persisting"] is None
    assert f["routine_clear"]["cleared"] == 0  # the PAC had no fault to clear
    await aq.shutdown()


async def test_read_only_server_sends_no_routine_clear(make_rig):
    rig = make_rig({"heartbeat_timeout": None}, read_only=True, **ROUTINE)
    rig.sim.set_fault("Estop")
    dome = rig.dome()
    await asyncio.sleep(0.8)
    f = json.loads(await dome.call("Action", "Faults", ""))
    assert "routine_clear" not in f and f["fault"] is True
    assert "CLEAR_FAULTS" not in rig.sim.commands()


@pytest.mark.parametrize("mode", [None, "engineering", "shadow"])
async def test_supervisor_stale_estop_cleared_in_any_mode(make_rig, mode):
    """Whatever the supervisor's mode (automatic fault clearing off), the
    stale latch goes without an operator, and the clear is on its timeline."""
    # Latched before the server starts (CI 2026-12-14: set just after, it
    # could land between the first routine pass's STATUS and its
    # CLEAR_FAULTS, and be cleared uncounted, with no timeline event).
    rig = make_rig(
        {"heartbeat_timeout": 2.0},
        before_start=lambda sim: sim.set_fault("Estop"),
        clear_faults_interval=1.0,
    )
    s = start_supervisor(rig, modes=None if mode is None else {"mode": mode})
    try:
        await wait_until(lambda: rig.sim.fault is None, 3, what="latch cleared")
        await wait_until(lambda: s.sup.fault is None, 3, what="supervisor fault cleared")
        await wait_until(
            lambda: s.timeline.events("enclosure_routine_clear"), 3, what="timeline event"
        )
        [ev] = s.timeline.events("enclosure_routine_clear")
        assert "Estop" in ev.detail["cleared"] and ev.detail["n"] == 1
        assert not s.sup.critical()
        assert s.sup.status()["fault_auto_clear"] is None  # not the supervisor's doing
        assert "CLEAR_ERRORS" not in rig.sim.commands()  # no ClearFaults went out
        if mode is None:
            await wait_until(s.sup.open_allowed, 3, what="open allowed")
    finally:
        await s.stop()


async def test_supervisor_persisting_estop_alarms_once(make_rig):
    rig = make_rig({"heartbeat_timeout": 2.0}, **ROUTINE)
    dome = rig.dome()
    rig.sim.set_fault("Estop active", clearable=False)
    await wait_until(lambda: rig.sim.commands().count("CLEAR_FAULTS") >= 2, 3, what="clears")
    f = await faults_text(dome)
    assert f["routine_clear"]["persisting"]
    s = start_supervisor(rig)
    try:
        await wait_until(lambda: s.sup.critical(), 3, what="E-stop alarm")
        await asyncio.sleep(1.5)  # many routine clears and supervisor passes
        estops = [a for a in s.sup.alarms if a.startswith("E-STOP")]
        assert len(estops) == 1, s.sup.alarms
        assert "could not clear it" in estops[0] and "release it" in estops[0]
        assert not s.sup.open_allowed() and rig.sim.fault == "Estop active"
        assert "CLEAR_ERRORS" not in rig.sim.commands()
        assert not s.timeline.events("enclosure_routine_clear")
        # Released at the enclosure: cleared without an operator.
        rig.sim.fault_clearable = True
        await wait_until(lambda: s.sup.fault is None, 3, what="supervisor fault cleared")
        assert not s.sup.critical() and s.timeline.events("estop_cleared")
        assert s.timeline.events("enclosure_routine_clear")
        assert len([a for a in s.sup.alarms if a.startswith("E-STOP")]) == 1
    finally:
        await s.stop()


async def test_regression_20261214_a_slow_close_is_not_a_failed_close(make_rig, caplog):
    """2026-12-14 21:32: CloseShutter was reported failed (and its task
    cancelled) while the PAC was still taking the close. ASCOM's
    CloseShutter is asynchronous: a close still in flight at the request's
    deadline carries on, ShutterStatus says closing, then closed."""
    rig = make_rig(
        {"heartbeat_timeout": 30.0, "slow_delay": 2.0},
        request_timeout=1.5,
        pac_kw={"command_timeout": 4.0, "max_attempts": 1, "resend_after": 5.0},
    )
    dome = rig.dome()
    await dome.call("Action", "Heartbeat", "")
    await dome.call("OpenShutter")
    await until_status(dome, OPEN, 5)
    await asyncio.sleep(0.2)
    rig.sim.set_mode("slow")
    t0 = time.monotonic()
    await dome.call("CloseShutter")  # no exception
    assert time.monotonic() - t0 < 1.5
    assert "carries on" in caplog.text
    rig.sim.set_mode("ok")
    await until_status(dome, CLOSED, 8)
    assert rig.sim.closed() and "CLOSE_SEQUENTIAL" in rig.sim.commands()


async def test_a_close_that_fails_late_is_a_shutter_error(make_rig):
    """A close in flight at the request's deadline that then fails: an open
    roof reports shutterError (the supervisor's cue), not open."""
    rig = make_rig(
        {"heartbeat_timeout": 30.0},
        request_timeout=1.0,
        pac_kw={"command_timeout": 2.0, "max_attempts": 1, "resend_after": 5.0},
    )
    dome = rig.dome()
    await dome.call("Action", "Heartbeat", "")
    await dome.call("OpenShutter")
    await until_status(dome, OPEN, 5)
    await asyncio.sleep(0.2)
    rig.sim.set_mode("hang")
    await dome.call("CloseShutter")  # answered at 0.5 s; the PAC is still silent
    await asyncio.sleep(2.5)  # the exchange times out
    rig.sim.set_mode("ok")
    assert rig.sim.open()
    await until_status(dome, ERROR, 3)


# -- a lone PAC timeout on an open command (n20261215) -------------------------------


@pytest.mark.parametrize("taken", [True, False], ids=["reply_lost", "command_lost"])
async def test_regression_20261215_a_lone_open_timeout_is_retried(make_rig, caplog, taken):
    """n20261215 02:22 UTC: Aqawan 1's OPEN_SHUTTER_1 (the second shutter,
    open_order [2, 1]) got no reply within the PAC client's 4 s; the open
    sequence failed, ShutterStatus read shutterError, and the supervisor
    closed and held the roof shut for its 30 min backoff on a clear night.
    Now STATUS is read again: a shutter that took the command (``taken``:
    the reply was lost) is waited for, one that did not gets the command
    again. Either way the enclosure opens and never reads shutterError."""
    rig = make_rig(
        {"heartbeat_timeout": 30.0},
        open_order=[2, 1],
        pac_kw={"command_timeout": 0.5, "max_attempts": 1, "resend_after": 1.0},
    )
    dome = rig.dome()
    await dome.call("Action", "Heartbeat", "")
    rig.sim.drop_reply("OPEN_SHUTTER_1", 1, execute=taken)
    await dome.call("OpenShutter")
    seen: set[int] = set()
    t0 = time.monotonic()
    s = None
    while s != OPEN:
        assert time.monotonic() - t0 < 10, f"not open: ShutterStatus {s}"
        await asyncio.sleep(0.02)
        try:
            s = await dome.get("ShutterStatus")
        except DriverException:  # the PAC still busy with the lost exchange
            continue  # unreadable, which the supervisor tolerates (heartbeat)
        seen.add(s)
    assert ERROR not in seen
    assert rig.sim.open()
    failed = [r for r in caplog.records if r.getMessage().startswith("open sequence failed")]
    assert "no complete reply" in caplog.text and not failed
    # Taken once either way; sent again only when the shutter did not move.
    assert rig.sim.commands().count("OPEN_SHUTTER_1") == 1
    assert ("sending OPEN_SHUTTER_1 again" in caplog.text) is (not taken)


async def test_open_timeouts_beyond_the_retries_are_a_shutter_error(make_rig, caplog):
    """A PAC that never takes the open command (every retry times out too)
    is still a failed open: shutterError, as before (the supervisor closes
    and backs off). A real fault during the retry is one at once."""
    rig = make_rig(
        {"heartbeat_timeout": 30.0},
        open_order=[2, 1],
        open_command_retries=1,
        pac_kw={"command_timeout": 0.5, "max_attempts": 1, "resend_after": 1.0},
    )
    dome = rig.dome()
    await dome.call("Action", "Heartbeat", "")
    rig.sim.drop_reply("OPEN_SHUTTER_1", 2, execute=False)
    await dome.call("OpenShutter")
    await wait_until(
        lambda: any(r.getMessage().startswith("open sequence failed") for r in caplog.records),
        10,
        what="the open failed",
    )
    await asyncio.sleep(1.5)  # the last lost exchange ends: STATUS readable again
    await until_status(dome, ERROR, 3)
    assert rig.sim.shutter_states() == ("CLOSED", "OPEN")
    assert rig.sim.commands().count("OPEN_SHUTTER_1") == 0  # both sends lost
    await dome.call("CloseShutter")
    await until_status(dome, CLOSED, 5)


def test_open_command_retries_config_is_checked():
    base = {"name": "a", "open_order": [1, 2]}
    assert AqawanConfig.from_dict(base).open_command_retries == 2
    assert AqawanConfig.from_dict({**base, "open_command_retries": 0}).open_command_retries == 0
    for bad in (-1, 1.5, True, "2"):
        with pytest.raises(ValueError, match="open_command_retries"):
            AqawanConfig.from_dict({**base, "open_command_retries": bad})


async def test_regression_20261215_supervisor_opens_through_a_lone_open_timeout(make_rig):
    """The supervisor's view of the same night: the open goes through, no
    lease is revoked for a shutter error, and no reopen backoff is set."""
    rig = make_rig(
        {"heartbeat_timeout": 30.0},
        open_order=[2, 1],
        pac_kw={"command_timeout": 0.5, "max_attempts": 1, "resend_after": 1.0},
    )
    rig.sim.drop_reply("OPEN_SHUTTER_1", 1, execute=False)
    s = start_supervisor(rig)
    try:
        lease = await asyncio.wait_for(s.sup.request_open("tester"), 10)

        async def renew() -> None:
            while True:
                lease.renew()
                await asyncio.sleep(0.2)

        renewer = asyncio.create_task(renew())
        await asyncio.wait_for(lease.wait_open(), 15)
        renewer.cancel()
        assert rig.sim.open() and not lease.revoked.is_set()
        assert not any("shutter in error" in a for a in s.sup.alarms), s.sup.alarms
        assert rig.sim.commands().count("OPEN_SHUTTER_1") == 1  # the re-send
        lease.release()
    finally:
        await s.stop()
