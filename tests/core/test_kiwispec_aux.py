"""KiwiSpec's auxiliary devices driven directly: the drivers, their
simulators, the Alpaca server, and the KiwiSpec service using it.

Fast tier: every device is a simulator, in process (``"url": "sim"``) or
on a registered loopback TCP port reached through pyserial's
``socket://`` URL (the same code path as an ``rfc2217://`` bridge). No
serial port is opened, nothing leaves the host.
"""

from __future__ import annotations

import asyncio
import json
import struct
import time

import httpx
import pytest

from robofast.alpaca_client import (
    AlpacaDevice,
    DriverException,
    InvalidOperationException,
    InvalidValueException,
    NotImplementedException,
)
from robofast.devices import dynamixel2 as dx
from robofast.devices import thorlabs_apt as apt
from robofast.devices.kiwispec_aux import AuxConfig
from robofast.devices.kiwispec_aux_server import KiwiSpecAuxConfig, KiwiSpecAuxServer
from robofast.devices.kiwispec_aux_sim import (
    APTSim,
    GaugeSim,
    LEDSim,
    OasisSim,
    TC200Sim,
    XMServoSim,
    serve,
)
from robofast.devices.kiwispec_serial import (
    BacklightLED,
    GaugeController,
    OasisChiller,
    SerialDeviceError,
)
from robofast.devices.kiwispec_service import KiwiSpecServer
from robofast.devices.kiwispec_sim import KiwiSpecSim, SimConfig
from robofast.devices.serial_url import (
    HardwareNotAllowed,
    PortConfig,
    PortTimeout,
    SerialURLPort,
    SimPort,
    check_url,
    open_port,
)
from robofast.devices.tc200 import TC200, TC200Error
from robofast.testing.checks import wait_until
from robofast.testing.processes import ROOT
from tests.core.test_kiwispec import FAST, run_job, service_config

serial = pytest.importorskip("serial")  # pyserial: the URL path

STAGE = {"in": 11.0, "flat": 68.0, "out": 102.0}
CPM = 25600.0


# -- the hardware gate -----------------------------------------------------------------


def test_gate_refuses_anything_that_may_be_hardware():
    with pytest.raises(HardwareNotAllowed, match="not loopback"):
        check_url("rfc2217://192.0.2.10:7001", allow_hardware=False, what="heater")
    with pytest.raises(HardwareNotAllowed, match="local serial port"):
        check_url("/dev/ttyUSB0", allow_hardware=False, what="heater")
    # Loopback alone is not enough: nothing verified listens there.
    with pytest.raises(HardwareNotAllowed):
        check_url("socket://127.0.0.1:9", allow_hardware=False, what="heater")
    assert check_url("sim", allow_hardware=False, what="x") == "sim"
    assert check_url("loop://", allow_hardware=False, what="x") == "loop://"
    # With the gate open the URL is used as given (resolved to an IP literal).
    assert check_url("rfc2217://192.0.2.10:7001", allow_hardware=True, what="h").startswith(
        "rfc2217://192.0.2.10:7001"
    )


def test_server_refuses_a_real_port_without_the_gate():
    cfg = KiwiSpecAuxConfig.from_dict(
        {"listen": "127.0.0.1:0", "heater": {"port": {"url": "rfc2217://192.0.2.10:7001"}}}
    )
    with pytest.raises(HardwareNotAllowed):
        KiwiSpecAuxServer(cfg)
    with pytest.raises(HardwareNotAllowed):
        KiwiSpecAuxServer(cfg, hardware=True)  # the config does not allow it


async def test_a_registered_simulator_passes_the_gate_through_pyserial():
    sims = serve(["heater"])
    try:
        url = check_url(sims.url("heater"), allow_hardware=False, what="heater")
        port = SerialURLPort(url, baud=115200, name="heater")
        try:
            tc = TC200(port)
            assert (await tc.status()).enabled
            assert await tc.temperature() == pytest.approx(54.6, abs=0.5)
        finally:
            port.close()
    finally:
        sims.close()


# -- the iodine cell heater ------------------------------------------------------------


async def test_heater_reads_and_verifies_the_set_point():
    sim = TC200Sim()
    tc = TC200(SimPort(sim), quiet=0.02)
    s = await tc.status()
    assert s.enabled and s.unit == "C" and not s.alarm
    assert await tc.setpoint() == 55.0
    assert await tc.set_setpoint(54.5) == 54.5
    assert sim.setpoint == 54.5
    with pytest.raises(TC200Error, match="CMD_ARG_INVALID"):
        await tc.set_setpoint(500.0)
    assert "*idn?" not in sim.commands


async def test_heater_enable_reads_status_before_the_toggle():
    sim = TC200Sim(enabled=True)
    tc = TC200(SimPort(sim), quiet=0.02)
    await tc.set_enabled(True)  # already on: no toggle
    assert "ens" not in sim.commands
    await tc.set_enabled(False)
    assert sim.commands[-3:] == ["stat?", "ens", "stat?"] and not sim.enabled
    await tc.set_enabled(False)
    assert sim.commands.count("ens") == 1


async def test_heater_toggle_that_does_not_take_is_not_repeated():
    sim = TC200Sim(enabled=False)
    sim.ens_broken = True
    tc = TC200(SimPort(sim), quiet=0.02)
    with pytest.raises(TC200Error, match="not toggling again"):
        await tc.set_enabled(True)
    assert sim.commands.count("ens") == 1


@pytest.mark.parametrize("query", ["setpoint", "temperature", "status"])
async def test_regression_20261213_a_garbled_heater_answer_is_asked_again(query):
    """n20261213 04:21 and 05:01 UTC: one garbled TC200 answer ('tset?'
    answered 't', then 'tact?') failed a spectrum each time. A read-only
    query is asked again."""
    sim = TC200Sim()
    sim.garble = 2
    tc = TC200(SimPort(sim), quiet=0.02)
    got = await getattr(tc, query)()
    assert got is not None and tc.retries == 2
    sim.garble = 3  # past query_retries: the error stands
    with pytest.raises(TC200Error, match=r"no number|not a hex status"):
        await getattr(tc, query)()


async def test_a_garbled_answer_to_a_change_is_not_repeated():
    """``tset=`` and ``ens`` (a toggle) are never sent twice; only the
    read-back after them is asked again."""
    sim = TC200Sim(enabled=False)
    tc = TC200(SimPort(sim), quiet=0.02)
    sim.garble = 1  # garbles the answer to 'tset=' (nothing to parse)
    assert await tc.set_setpoint(54.0) == 54.0
    assert sum(c.startswith("tset=") for c in sim.commands) == 1
    sim.garble = 0
    await tc.status()
    n = len(sim.commands)
    tc_on = await tc.set_enabled(True)
    assert tc_on.enabled and sim.commands[n:].count("ens") == 1


async def test_heater_silent_fails_within_its_bound():
    sim = TC200Sim()
    sim.silent = True
    tc = TC200(SimPort(sim), timeout=0.2, quiet=0.02)
    t0 = time.monotonic()
    with pytest.raises(PortTimeout):
        await tc.temperature()
    assert time.monotonic() - t0 < 1.0


async def test_heater_refuses_commands_off_its_allowlist():
    tc = TC200(SimPort(TC200Sim()))
    with pytest.raises(TC200Error, match="refusing"):
        await tc._ask("tmax=200")


# -- the iodine stage (Thorlabs APT) --------------------------------------------------------


def test_apt_message_layout():
    # MGMSG_MOT_MOVE_ABSOLUTE, 6 data bytes, dest 0x50 | 0x80, source 0x01.
    msg = apt.long_message(apt.MOT_MOVE_ABSOLUTE, struct.pack("<Hi", 1, 1000))
    assert msg.hex() == "53040600d0010100e8030000"
    assert apt.short_message(apt.MOT_MOVE_HOME, 1).hex() == "430401005001"


def apt_stage(sim: APTSim, **kw) -> apt.APTStage:
    cfg = apt.APTConfig(
        counts_per_mm=CPM, poll_interval=0.02, status_max_age=0.0, timeout=0.5, **kw
    )
    stage = apt.APTStage(SimPort(sim), cfg)
    stage.start()
    return stage


async def test_apt_identifies_and_moves():
    sim = APTSim(counts_per_mm=CPM, position=11.0, velocity=200.0)
    stage = apt_stage(sim)
    try:
        await stage.connect()
        assert stage.info is not None and stage.info["model"] == "BSC101"
        assert await stage.position_mm() == pytest.approx(11.0)
        await stage.move_mm(68.0)
        assert await stage.moving()
        await wait_until(lambda: stage.job is None, 3.0)
        assert await stage.position_mm() == pytest.approx(68.0)
        assert stage.fault is None
        assert apt.MOT_MOVE_COMPLETED in [e for _, e in stage.events]
        with pytest.raises(ValueError, match="outside the travel"):
            await stage.move_mm(151.0)
        assert set(sim.commands) <= apt.SENT
    finally:
        await stage.shutdown()


async def test_apt_status_bits_query_for_older_firmware():
    sim = APTSim(counts_per_mm=CPM, position=102.0, status_query="bits")
    stage = apt_stage(sim, status_query="bits")
    try:
        await stage.connect()
        assert await stage.position_mm() == pytest.approx(102.0)
        assert apt.MOT_REQ_STATUSUPDATE not in sim.commands
    finally:
        await stage.shutdown()


async def test_apt_refuses_moves_until_homed_and_homing_moves_to_zero_first():
    sim = APTSim(counts_per_mm=CPM, homed=False, home_time=0.3, velocity=500.0)
    stage = apt_stage(sim)
    try:
        await stage.connect()
        with pytest.raises(RuntimeError, match="not homed"):
            await stage.move_mm(11.0)
        await stage.home()
        await wait_until(lambda: sim.homed and stage.job is None, 3.0)
        await stage.move_mm(11.0)
        await wait_until(lambda: stage.job is None, 3.0)
        # Homed and away from 0: homing first moves to 0 (legacy), then homes.
        sim.commands.clear()
        await stage.home()
        assert await stage.moving()
        await wait_until(lambda: not stage._pending_home or stage._pending_home.done(), 5.0)
        await wait_until(lambda: stage.job is None, 5.0)
        moves = [c for c in sim.commands if c in (apt.MOT_MOVE_ABSOLUTE, apt.MOT_MOVE_HOME)]
        assert moves == [apt.MOT_MOVE_ABSOLUTE, apt.MOT_MOVE_HOME]
        assert sim.position_mm == 0.0 and stage.fault is None
    finally:
        await stage.shutdown()


async def test_apt_stuck_move_is_stopped_and_reported():
    sim = APTSim(counts_per_mm=CPM, velocity=10.0)
    sim.stuck = True
    stage = apt_stage(sim, move_timeout=0.3)
    try:
        await stage.connect()
        await stage.move_mm(100.0)
        await wait_until(lambda: stage.job is None, 3.0)
        assert "did not finish within 0.3 s" in (stage.fault or "")
        assert apt.MOT_MOVE_STOP in sim.commands
    finally:
        await stage.shutdown()


async def test_apt_dead_controller_fails_with_a_clear_error():
    sim = APTSim()
    sim.silent = True
    stage = apt_stage(sim)
    with pytest.raises(PortTimeout, match="not an APT controller"):
        await stage.connect()


# -- the backlight (Dynamixel + LED) ---------------------------------------------------------


def test_dynamixel_packets_match_legacy():
    # Legacy com.py's literal packets: goal position 1536 (in) and 1024 (out).
    goal = struct.pack("<H", dx.ADDR_GOAL_POSITION)
    assert dx.packet(1, dx.WRITE, goal + struct.pack("<i", 1536)).hex().upper() == (
        "FFFFFD00010900037400000600009909"
    )
    assert dx.packet(1, dx.WRITE, goal + struct.pack("<i", 1024)).hex().upper() == (
        "FFFFFD0001090003740000040000B289"
    )
    assert dx.degrees_to_counts(-45) == 1535 and dx.degrees_to_counts(-90) == 1023
    assert dx.unstuff(dx.stuff(b"\x01\xff\xff\xfd\x02")) == b"\x01\xff\xff\xfd\x02"


async def test_servo_refuses_writes_outside_its_table():
    servo = dx.XMServo(SimPort(XMServoSim()), 1)
    with pytest.raises(dx.ServoError, match="refusing"):
        await servo.write(7, b"\x02")  # the ID
    assert (await servo.ping())["model"] == XMServoSim.MODEL


async def test_silent_servo_names_what_to_check():
    sim = XMServoSim()
    sim.silent = True
    servo = dx.XMServo(SimPort(sim, name="backlight servo"), 1, timeout=0.2)
    with pytest.raises(dx.ServoTimeout, match=r"Dynamixel ID 1 did not answer PING.*57600"):
        await servo.ping()


async def test_led_switches_and_reads_nothing_back():
    sim = LEDSim()
    led = BacklightLED(SimPort(sim), timeout=0.05, quiet=0.02)
    await led.set(True)
    assert sim.on and led.on
    await led.set(False)
    assert sim.commands == ["n8", "f8"]


# -- vacuum and chiller: read only -------------------------------------------------------------


async def test_gauges_send_only_their_two_queries():
    sim = GaugeSim(pump=1.0e3, spec=2.3e-3)
    g = GaugeController(SimPort(sim))
    assert await g.pressure(2) == pytest.approx(2.3e-3)
    assert await g.pressure(1) == pytest.approx(1.0e3)
    assert sim.commands == ["#  RDCG2", "#  RDCG1"]
    with pytest.raises(SerialDeviceError, match="refusing"):
        await g.ask("#  SV")  # anything but a gauge read
    with pytest.raises(ValueError):
        await g.pressure(3)


async def test_gauge_error_answer_is_an_error():
    sim = GaugeSim(address="01")
    g = GaugeController(SimPort(sim))  # wrong address: the controller says '?'
    with pytest.raises(SerialDeviceError):
        await g.pressure(2)
    g = GaugeController(SimPort(sim), address="01")
    assert await g.pressure(2) == pytest.approx(2.3e-3)


async def test_chiller_reading_and_faults():
    sim = OasisSim(temp=15.4, setpoint=15.0, faults=0b0100)
    c = OasisChiller(SimPort(sim))
    r = await c.read()
    assert r["temp"] == 15.4 and r["setpoint"] == 15.0
    assert r["status"]["run"] and r["faults"]["pump_fail"]
    assert r["fault"] == "pump_fail"
    assert set(sim.commands) <= OasisChiller.allowed
    with pytest.raises(SerialDeviceError):
        await c.ask("SETTEMP 10")


# -- the Alpaca server ---------------------------------------------------------------------


def aux_config(**over) -> KiwiSpecAuxConfig:
    d = {
        "name": "test",
        "listen": "127.0.0.1:0",
        "request_timeout": 4.0,
        "heater": {"port": "sim"},
        "stage": {
            "port": {"url": "sim", "sim": {"counts_per_mm": CPM, "velocity": 300.0}},
            "positions": STAGE,
            "counts_per_mm": CPM,
            "poll_interval": 0.02,
            "status_max_age": 0.0,
        },
        "backlight": {"led_port": "sim", "servo_port": "sim", "max_on": 60.0},
        "telemetry": {"gauges": "sim", "chiller": "sim", "max_age": 0.0},
        **over,
    }
    return KiwiSpecAuxConfig.from_dict(d)


@pytest.fixture
def aux_server():
    server = KiwiSpecAuxServer(aux_config()).start()
    yield server
    server.stop()


async def connected(server: KiwiSpecAuxServer, kind: str, n: int = 0) -> AlpacaDevice:
    dev = AlpacaDevice(server.address, kind, n)
    await dev.connect(timeout=5)
    return dev


async def test_server_lists_its_devices(aux_server):
    assert aux_server.devices == ("switch", "filterwheel", "switch/1", "switch/2")
    async with httpx.AsyncClient() as c:
        r = await c.get(f"http://{aux_server.address}/management/v1/configureddevices")
    kinds = [(d["DeviceType"], d["DeviceNumber"]) for d in r.json()["Value"]]
    assert kinds == [("Switch", 0), ("FilterWheel", 0), ("Switch", 1), ("Switch", 2)]


async def test_heater_switch(aux_server):
    sim = aux_server.sim("heater")
    sw = await connected(aux_server, "switch", 0)
    t = 5
    names = [await sw.get("GetSwitchName", timeout=t, Id=i) for i in range(4)]
    assert names == ["heater_enabled", "heater_setpoint", "cell_temperature", "heater_alarm"]
    assert await sw.get("GetSwitch", timeout=t, Id=0) is True
    assert await sw.get("GetSwitchValue", timeout=t, Id=2) == pytest.approx(54.6, abs=0.5)
    await sw.put("SetSwitchValue", timeout=t, Id=1, Value=54.0)
    assert sim.setpoint == 54.0
    with pytest.raises(InvalidValueException):
        await sw.put("SetSwitchValue", timeout=t, Id=1, Value=90.0)  # above setpoint_max
    await sw.put("SetSwitch", timeout=t, Id=0, State=False)
    assert not sim.enabled
    assert sim.commands.count("ens") == 1
    with pytest.raises(NotImplementedException):
        await sw.put("SetSwitchValue", timeout=t, Id=2, Value=50.0)
    assert await sw.get("CanWrite", timeout=t, Id=3) is False
    await sw.aclose()


async def test_stage_filterwheel(aux_server):
    sim = aux_server.sim("stage")
    fw = await connected(aux_server, "filterwheel")
    t = 5
    assert await fw.get("Names", timeout=t) == ["in", "flat", "out"]
    assert await fw.get("Position", timeout=t) == 0
    await fw.put("Position", timeout=t, Position=2)
    assert await fw.get("Position", timeout=t) == -1
    for _ in range(100):
        if await fw.get("Position", timeout=t) == 2:
            break
        await asyncio.sleep(0.05)
    assert sim.position_mm == pytest.approx(102.0)
    status = json.loads(await fw.put("Action", timeout=t, Action="Status", Parameters=""))
    assert status["name"] == "out" and status["homed"]
    await fw.put("Action", timeout=t, Action="MoveMM", Parameters="50")
    await asyncio.sleep(0.5)
    with pytest.raises(InvalidOperationException, match="not at a named position"):
        await fw.get("Position", timeout=t)
    with pytest.raises(InvalidValueException):
        await fw.put("Action", timeout=t, Action="MoveMM", Parameters="200")
    await fw.aclose()


async def test_a_disabled_position_is_listed_but_refused():
    cfg = aux_config(
        stage={
            "port": {"url": "sim", "sim": {"counts_per_mm": CPM}},
            "positions": STAGE,
            "counts_per_mm": CPM,
            "disabled": ["flat"],
        },
        backlight=None,
        telemetry=None,
        heater=None,
    )
    server = KiwiSpecAuxServer(cfg).start()
    try:
        fw = await connected(server, "filterwheel")
        assert await fw.get("Names", timeout=5) == ["in", "flat", "out"]
        with pytest.raises(InvalidOperationException, match="disabled"):
            await fw.put("Position", timeout=5, Position=1)
        assert server.sim("stage").position_mm == pytest.approx(11.0)
        await fw.aclose()
    finally:
        server.stop()
    with pytest.raises(ValueError, match="disabled"):
        aux_config(stage={"port": "sim", "positions": STAGE, "disabled": ["nowhere"]})


async def test_stage_without_a_confirmed_scale_is_refused():
    cfg = aux_config(
        stage={"port": "sim", "positions": STAGE, "counts_per_mm": None},
        backlight=None,
        telemetry=None,
        heater=None,
    )
    server = KiwiSpecAuxServer(cfg).start()
    try:
        fw = await connected(server, "filterwheel")
        with pytest.raises(InvalidOperationException, match="counts_per_mm"):
            await fw.get("Position", timeout=5)
        with pytest.raises(InvalidOperationException, match="counts_per_mm"):
            await fw.put("Position", timeout=5, Position=0)
        status = json.loads(await fw.put("Action", timeout=5, Action="Status", Parameters=""))
        assert status["position_mm"] is None and isinstance(status["counts"], int)
        await fw.aclose()
    finally:
        server.stop()


async def wait_value(dev: AlpacaDevice, i: int, want: float, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            if await dev.get("GetSwitchValue", timeout=5, Id=i) == want:
                return
        except DriverException:
            pass  # the arm between positions
        assert time.monotonic() < deadline, f"switch {i} never read {want}"
        await asyncio.sleep(0.05)


async def test_backlight_switch_and_its_interlock(aux_server):
    led, servo = aux_server.sim("backlight LED"), aux_server.sim("backlight servo")
    bl = await connected(aux_server, "switch", 1)
    t = 5
    names = [await bl.get("GetSwitchName", timeout=t, Id=i) for i in range(3)]
    assert names == ["backlight_arm", "backlight_led", "backlight"]
    assert led.commands == ["f8"]  # the LED off on connect
    assert await bl.get("GetSwitchValue", timeout=t, Id=0) == 0  # arm out
    # The LED turns on only with the arm in the beam.
    with pytest.raises(InvalidOperationException, match="only with the arm"):
        await bl.put("SetSwitch", timeout=t, Id=1, State=True)
    assert not led.on
    await bl.put("SetSwitch", timeout=t, Id=0, State=True)  # returns once there
    assert servo.position == dx.degrees_to_counts(-45) and servo.torque
    await bl.put("SetSwitch", timeout=t, Id=1, State=True)
    assert led.on and await bl.get("GetSwitch", timeout=t, Id=2) is True
    # Arm out turns the LED off first.
    await bl.put("SetSwitch", timeout=t, Id=0, State=False)
    assert not led.on and led.history[-1][1] is False
    assert servo.position == dx.degrees_to_counts(-90) and not servo.torque
    # The guider's on/off.
    await bl.put("SetSwitch", timeout=t, Id=2, State=True)
    assert led.on and servo.position == dx.degrees_to_counts(-45)
    await bl.put("SetSwitch", timeout=t, Id=2, State=False)
    assert not led.on and servo.position == dx.degrees_to_counts(-90)
    # Legacy's order for every arm move: torque off, position mode, torque on, goal.
    addrs = [struct.unpack("<H", p[:2])[0] for inst, p in servo.commands if inst == dx.WRITE]
    assert addrs[:4] == [64, 11, 64, 116]
    await bl.aclose()


async def test_backlight_failsafe_turns_the_led_off_and_the_arm_out():
    server = KiwiSpecAuxServer(
        aux_config(backlight={"led_port": "sim", "servo_port": "sim", "max_on": 0.6})
    ).start()
    try:
        led = server.sim("backlight LED")
        bl = await connected(server, "switch", 1)
        await bl.put("SetSwitch", timeout=5, Id=2, State=True)
        assert led.on
        await wait_until(lambda: not led.on, 3.0)
        await wait_value(bl, 0, 0.0)
        status = json.loads(await bl.put("Action", timeout=5, Action="Status", Parameters=""))
        assert status["failsafe_events"]
        await bl.aclose()
    finally:
        server.stop()


async def test_dead_servo_fails_cleanly_and_the_led_still_turns_off():
    server = KiwiSpecAuxServer(
        aux_config(
            backlight={"led_port": "sim", "servo_port": "sim", "servo_timeout": 0.2},
            heater=None,
            stage=None,
            telemetry=None,
        )
    )
    server.sim("backlight servo").silent = True
    server.start()
    try:
        bl = await connected(server, "switch")
        with pytest.raises(Exception, match="Dynamixel ID 1 did not answer"):
            await bl.get("GetSwitchValue", timeout=5, Id=0)
        with pytest.raises(Exception, match="Dynamixel ID 1 did not answer"):
            await bl.put("SetSwitch", timeout=5, Id=2, State=True)
        assert not server.sim("backlight LED").on
        status = json.loads(await bl.put("Action", timeout=5, Action="Status", Parameters=""))
        assert "did not answer" in status["arm_error"] and status["arm"] is None
        await bl.aclose()
    finally:
        server.stop()


async def test_telemetry_is_read_only(aux_server):
    sw = await connected(aux_server, "switch", 2)
    t = 5
    n = await sw.get("MaxSwitch", timeout=t)
    names = [await sw.get("GetSwitchName", timeout=t, Id=i) for i in range(n)]
    assert names[:2] == ["spec_pressure", "pump_pressure"]
    assert "chiller_temperature" in names and "chiller_fault" in names
    assert await sw.get("GetSwitchValue", timeout=t, Id=0) == pytest.approx(2.3e-3)
    for i in range(n):
        assert await sw.get("CanWrite", timeout=t, Id=i) is False
        with pytest.raises(NotImplementedException):
            await sw.put("SetSwitch", timeout=t, Id=i, State=False)
    status = json.loads(await sw.put("Action", timeout=t, Action="Status", Parameters=""))
    assert status["chiller"]["temp"] == 15.0
    gauges = aux_server.sim("vacuum gauges")
    assert set(gauges.commands) <= {"#  RDCG1", "#  RDCG2"}
    await sw.aclose()


async def test_server_over_pyserial_urls():
    """The whole server with every port a ``socket://`` URL to a registered
    loopback simulator (the path a ``rfc2217://`` bridge takes)."""
    sims = serve(params={"stage": {"counts_per_mm": CPM, "velocity": 300.0}})
    try:
        u = sims.urls()
        cfg = aux_config(
            heater={"port": u["heater"]},
            stage={
                "port": {"url": u["stage"]},
                "positions": STAGE,
                "counts_per_mm": CPM,
                "poll_interval": 0.02,
            },
            backlight={"led_port": u["led"], "servo_port": u["servo"]},
            telemetry={"gauges": u["gauges"], "chiller": u["chiller"]},
        )
        server = KiwiSpecAuxServer(cfg).start()
        try:
            assert server.registration is None  # its ports are not all in process
            sw = await connected(server, "switch", 0)
            assert await sw.get("GetSwitchValue", timeout=5, Id=1) == 55.0
            fw = await connected(server, "filterwheel")
            assert await fw.get("Position", timeout=5) == 0
            cc = await connected(server, "switch", 1)
            assert await cc.get("GetSwitchValue", timeout=5, Id=0) == 0  # arm out
            tel = await connected(server, "switch", 2)
            assert await tel.get("GetSwitchValue", timeout=5, Id=1) == pytest.approx(1.0e3)
            for d in (sw, fw, cc, tel):
                await d.aclose()
        finally:
            server.stop()
    finally:
        sims.close()


def test_port_config_and_the_simulator_flag():
    pc = PortConfig.from_dict("rfc2217://spectrograph-pc:7001", baud=115200, what="heater")
    assert pc.url.startswith("rfc2217://") and pc.baud == 115200 and not pc.is_sim
    with pytest.raises(ValueError, match="unknown keys"):
        PortConfig.from_dict({"url": "sim", "parity": "E"}, baud=9600, what="x")
    port = open_port(PortConfig(), TC200Sim, allow_hardware=False, what="heater")
    assert isinstance(port, SimPort)


def test_minerva_example_config_loads_and_needs_the_gate():
    path = ROOT / "sites" / "minerva" / "kiwispec_aux.example.json"
    cfg = KiwiSpecAuxConfig.from_dict(json.loads(path.read_text()))
    assert cfg.stage is not None and list(cfg.stage.positions) == ["in", "flat", "out"]
    assert cfg.stage.disabled == ["flat"]  # the slit-flat lamp is dead
    assert all(pc.url.startswith("rfc2217://") for _, pc in cfg.ports())
    assert not cfg.allow_hardware
    with pytest.raises(HardwareNotAllowed):
        KiwiSpecAuxServer(cfg)


def test_no_valve_or_pump_control_anywhere():
    """The aux devices can read the vacuum, never control it (docs)."""
    import robofast.devices.kiwispec_serial as ks

    assert GaugeController(SimPort(GaugeSim())).allowed == {"#  RDCG1", "#  RDCG2"}
    source = (ROOT / "robofast" / "devices" / "kiwispec_aux_server.py").read_text().lower()
    for word in ("ventvalve", "pumpvalve", "vent_valve", "pump_valve"):
        assert word not in source
    assert not any(c.startswith(("SETTEMP ", "RUN", "STOP")) for c in ks.OasisChiller.allowed)


# -- the KiwiSpec service through the aux server ----------------------------------------------


def test_aux_config():
    cfg = AuxConfig.from_dict({"address": "127.0.0.1:11170", "heater": None})
    assert cfg.heater is None and cfg.backlight == 1 and cfg.telemetry == 2 and cfg.stage
    with pytest.raises(ValueError, match="address"):
        AuxConfig.from_dict({"heater": 0})
    with pytest.raises(ValueError, match="unknown keys"):
        AuxConfig.from_dict({"address": "x:1", "valves": True})


@pytest.fixture
async def legacy_sim():
    s = await KiwiSpecSim(SimConfig(**FAST)).start()
    yield s
    await s.stop()


async def kiwispec_with_aux(legacy_sim, aux_server, **aux):
    cfg = service_config(
        legacy_sim,
        flux_source="none",
        aux={"address": aux_server.address, "chiller": True, "timeout": 3.0, **aux},
    )
    return await KiwiSpecServer(cfg).start(status_loop=False)


AUX_ROUTED = {
    "cell_heater_temp",
    "cell_heater_get_set_temp",
    "cell_heater_set_temp",
    "cell_heater_on",
    "cell_heater_off",
    "i2stage_get_pos",
    "i2stage_move",
    "i2stage_movef",
    "get_spec_pressure",
    "get_pump_pressure",
    "backlight_on",
    "backlight_off",
}


async def test_service_uses_the_aux_devices_and_writes_their_header(legacy_sim, aux_server):
    service = await kiwispec_with_aux(legacy_sim, aux_server)
    heater = aux_server.sim("heater")
    stage = aux_server.sim("stage")
    stage.travel = (0.0, 150.0)
    try:
        async with httpx.AsyncClient(base_url=service.url, timeout=20) as http:
            r = await http.post("/configure", json={"iodine": "out"})
            assert r.status_code == 200, r.text
            assert stage.position_mm == pytest.approx(102.0)
            job = await run_job(
                http,
                "/expose",
                {"kind": "science", "exptime": 0.3, "object": "HD1", "telescopes": ["T1"]},
            )
            assert job["state"] == "done", job
            res = job["results"][0]
            assert res["iodine"]["name"] == "in" and stage.position_mm == pytest.approx(11.0)
            header = legacy_sim.files[res["file"]]["header"]
            assert header["I2TEMPA"][0] == pytest.approx(heater.temp, abs=0.5)
            assert header["I2TEMPS"][0] == 55.0
            assert header["I2POSAS"][0] == "in" and header["I2POSAF"][0] == pytest.approx(11.0)
            r = await http.post("/backlight", json={"on": True})
            assert r.status_code == 200, r.text
            assert aux_server.sim("backlight LED").on
            r = await http.post("/backlight", json={"on": False})
            assert r.status_code == 200, r.text
            assert not aux_server.sim("backlight LED").on
            await service.kiwispec.refresh()
            st = (await http.get("/status")).json()
            assert st["readings"]["spec_pressure"]["value"] == pytest.approx(2.3e-3)
            assert st["readings"]["chiller"]["value"]["temp"] == 15.0
            assert st["readings"]["heater_setpoint"]["value"] == 55.0
        # None of the aux devices' commands went to the legacy server.
        assert not set(legacy_sim.commands) & AUX_ROUTED
    finally:
        await service.stop()


async def test_failed_heater_read_writes_unknown_not_nothing(legacy_sim, aux_server):
    service = await kiwispec_with_aux(legacy_sim, aux_server, timeout=1.5)
    try:
        aux_server.sim("heater").silent = True
        async with httpx.AsyncClient(base_url=service.url, timeout=30) as http:
            job = await run_job(
                http, "/expose", {"kind": "bias", "exptime": 0.0, "object": "bias"}, wait=25
            )
            assert job["state"] == "done", job
            res = job["results"][0]
            header = legacy_sim.files[res["file"]]["header"]
            assert header["I2TEMPA"][0] == "UNKNOWN"
            assert header["I2TEMPS"][0] == "UNKNOWN"
            assert any("UNKNOWN" in w for w in res["warnings"])
    finally:
        await service.stop()


async def test_legacy_headers_carry_both_heater_keys(legacy_sim):
    """Without aux, every frame (not only science) gets I2TEMPA and I2TEMPS."""
    service = await KiwiSpecServer(service_config(legacy_sim, flux_source="none")).start(
        status_loop=False
    )
    try:
        async with httpx.AsyncClient(base_url=service.url, timeout=20) as http:
            job = await run_job(http, "/expose", {"kind": "dark", "exptime": 0.1, "object": "d"})
            header = legacy_sim.files[job["results"][0]["file"]]["header"]
            assert header["I2TEMPS"][0] == legacy_sim.heater_setpoint
            assert isinstance(header["I2TEMPA"][0], float)
    finally:
        await service.stop()


async def test_the_flat_position_needs_the_slit_flat_lamp(legacy_sim):
    """'flat' puts the (dead) slit-flat lamp in the beam: refused unless the
    site turns slit_flat_led on."""
    service = await KiwiSpecServer(service_config(legacy_sim, slit_flat_led=False)).start(
        status_loop=False
    )
    try:
        async with httpx.AsyncClient(base_url=service.url, timeout=20) as http:
            r = await http.post("/configure", json={"iodine": "flat"})
            assert r.status_code == 400 and "slit-flat" in r.text
    finally:
        await service.stop()


# -- the iodine stage: a first home that overruns, and shutdown (JDE 2026-12-04) --------

#: A home bound that still covers a full traverse (150 mm at 1000 mm/s + 0.2 s).
QUICK_HOME = dict(home_timeout=0.5, home_velocity=1000.0, home_margin=0.2)


def reopening(sim: APTSim, opened: list):
    def reopen(old):
        old.close()
        new = SimPort(sim)
        opened.append(new)
        return new

    return reopen


async def test_apt_home_that_overruns_is_retried_on_a_reopened_port():
    """JDE: the Thorlabs stage can time out on its first home (APT's timeout
    is shorter than a full traverse); closing and starting again usually
    fixes it. The first home here never finishes: it is stopped, the port
    closed and opened again, and the second home succeeds."""
    sim = APTSim(counts_per_mm=CPM, homed=False, home_time=0.1)
    sim.home_failures = 1
    opened: list = []
    cfg = apt.APTConfig(
        counts_per_mm=CPM, poll_interval=0.02, status_max_age=0.0, timeout=0.5, **QUICK_HOME
    )
    first = SimPort(sim)
    stage = apt.APTStage(first, cfg, reopen=reopening(sim, opened))
    stage.start()
    try:
        await stage.connect()
        await stage.home()
        await wait_until(lambda: sim.homed, 5.0, what="homed on the retry")
        await wait_until(lambda: stage.job is None and not stage._homing_pending(), 3.0)
        assert stage.fault is None
        assert stage.reopened == 1 and first.closed and stage.port is opened[0]
        assert sim.commands.count(apt.MOT_MOVE_HOME) == 2
        assert apt.MOT_MOVE_STOP in sim.commands  # the overrunning home was stopped
        assert (await stage.status())["port_reopened"] == 1
    finally:
        await stage.shutdown()


@pytest.mark.parametrize("retries, failures", [(0, 1), (1, 2)])
async def test_apt_home_that_keeps_overrunning_is_reported(retries, failures):
    sim = APTSim(counts_per_mm=CPM, homed=False, home_time=0.1)
    sim.home_failures = failures
    cfg = apt.APTConfig(
        counts_per_mm=CPM,
        poll_interval=0.02,
        status_max_age=0.0,
        timeout=0.5,
        home_retries=retries,
        **QUICK_HOME,
    )
    stage = apt.APTStage(SimPort(sim), cfg, reopen=reopening(sim, []))
    stage.start()
    try:
        await stage.connect()
        await stage.home()
        await wait_until(lambda: stage.fault is not None, 5.0, what="the home reported failed")
        assert "home did not finish within 0.5 s" in stage.fault
        assert stage.reopened == retries
        assert sim.commands.count(apt.MOT_MOVE_HOME) == retries + 1
        assert not sim.homed
    finally:
        await stage.shutdown()


def test_home_timeout_must_cover_a_full_traverse():
    # 150 mm at 1 mm/s + 30 s: 180 s is the least home_timeout.
    apt.APTConfig(counts_per_mm=CPM).check()
    assert apt.APTConfig(counts_per_mm=CPM).full_traverse_home() == 180.0
    with pytest.raises(ValueError, match=r"150 mm at 1 mm/s \+ 30 s = 180 s"):
        apt.APTConfig(counts_per_mm=CPM, home_timeout=120.0).check()
    with pytest.raises(ValueError, match="shorter than a full traverse"):
        apt.APTStage(SimPort(APTSim()), apt.APTConfig(counts_per_mm=CPM, home_velocity=0.5))
    with pytest.raises(ValueError, match="stage: home_timeout"):
        aux_config(
            stage={"port": "sim", "positions": STAGE, "counts_per_mm": CPM, "home_timeout": 60}
        )


@pytest.mark.parametrize("disable", [False, True])
async def test_apt_shutdown_stops_the_motion(disable):
    sim = APTSim(counts_per_mm=CPM, position=11.0, velocity=5.0)
    stage = apt_stage(sim, disable_on_shutdown=disable)
    await stage.connect()
    await stage.move_mm(140.0)
    assert sim.moving
    await stage.shutdown()
    assert not sim.moving and apt.MOT_MOVE_STOP in sim.commands
    assert sim.enabled is not disable
    assert 11.0 < sim.position_mm < 140.0


async def test_apt_shutdown_of_a_resting_stage_sends_no_stop():
    sim = APTSim(counts_per_mm=CPM, position=11.0)
    stage = apt_stage(sim)
    await stage.connect()
    await stage.shutdown()
    assert apt.MOT_MOVE_STOP not in sim.commands
    assert apt.MOD_SET_CHANENABLESTATE not in sim.commands


async def test_aux_server_reopens_the_stage_port_and_stops_the_stage_at_shutdown():
    stage_cfg = {
        "port": {
            "url": "sim",
            "sim": {"counts_per_mm": CPM, "velocity": 300.0, "home_time": 0.1},
        },
        "positions": STAGE,
        "counts_per_mm": CPM,
        "poll_interval": 0.02,
        "status_max_age": 0.0,
        **QUICK_HOME,
    }
    server = KiwiSpecAuxServer(aux_config(stage=stage_cfg)).start()
    sim = server.sim("stage")
    first = server.opened["stage"]
    try:
        sim.home_failures = 1
        server._run_sync(server.stage.home())
        await wait_until(
            lambda: server.stage.apt.reopened == 1 and sim.homed and server.stage.apt.job is None,
            5.0,
        )
        assert server.stage.apt.fault is None
        assert first.closed and server.opened["stage"] is not first
        assert server.sim("stage") is sim  # the simulator keeps its state
        sim.velocity = 1.0
        server._run_sync(server.stage.move_mm(140.0))
        assert sim.moving
    finally:
        server.stop()
    assert not sim.moving and apt.MOT_MOVE_STOP in sim.commands
    assert server.opened["stage"].closed


async def test_serial_url_port_opens_a_real_rfc2217_bridge():
    """An ``rfc2217://`` URL through pyserial's real RFC 2217 client (the
    socket:// tests take another path): a loopback RFC 2217 server (pyserial's
    PortManager over ``loop://``, as the KiwiSpec PC's bridge) must open, and
    bytes must round-trip. Regression: 2026-12-05 the aux server died at open
    with ``NotImplementedError: write_timeout is currently not supported``."""
    import socket
    import threading

    import serial
    import serial.rfc2217

    from robofast.devices.serial_url import SerialURLPort

    lsock = socket.socket()
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(1)
    port = lsock.getsockname()[1]
    stop = threading.Event()

    def bridge() -> None:
        conn, _ = lsock.accept()
        conn.settimeout(0.05)
        ser = serial.serial_for_url("loop://", timeout=0.05)

        class _Conn:  # PortManager writes its telnet negotiation with .write()
            def write(self, data: bytes) -> None:
                conn.sendall(data)

        mgr = serial.rfc2217.PortManager(ser, _Conn())
        while not stop.is_set():
            try:
                data = conn.recv(1024)
                if not data:
                    break
                ser.write(b"".join(mgr.filter(data)))
            except TimeoutError:
                pass
            out = ser.read(ser.in_waiting or 1)
            if out:
                conn.sendall(b"".join(mgr.escape(out)))
            mgr.check_modem_lines()
        conn.close()

    t = threading.Thread(target=bridge, daemon=True)
    t.start()
    try:
        p = await asyncio.to_thread(
            SerialURLPort, f"rfc2217://127.0.0.1:{port}", baud=115200, name="heater"
        )
        try:
            await p.write(b"tact?\r")
            assert await p.read_until(b"\r", timeout=5) == b"tact?\r"
        finally:
            p.close()
    finally:
        stop.set()
        t.join(5)
        lsock.close()
