"""The mount's fixed waits and the ``reenable`` rung (docs/recovery.md, "The
mount's waits" and "Re-enabling the mount").

MINERVA 2026-12-07: JDE recovered T2 (an altitude drive fault, 29606) by
hand with motors disable, mount disconnect, connect, motors enable, home;
T3 (a flaky azimuth commutation, "Timeout during phase 3") needed the same
after a panel power cycle. T2 2026-12-04 03:15: robofast sent MotorsEnable
7 s after MountConnect, with the PWI server's setmodel in flight: an
altitude drive fault (29606), and the ladder gave up. Legacy cdk700.py
slept fixed times between every step (connect 10 s, enable 5.25 s, an
enable retried after 5 s, the panel off 60 s).

Here: on the PWI2 simulator through robofast's PWI server (a drive fault on
the first enable, recovered by ``reenable`` with no power cycle; one axis
disabled; an axis lost mid-home), the PDU server's two-step cycle
(``off_time``), and on a virtual clock (:class:`FakePWI`) T2's 2026-12-04
power cycle replayed with the gaps between the steps asserted.
A whole night with T2's drive faulting is in tests/core/test_fault_nights.py
(``test_a_mount_drive_fault_mid_night``)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from robofast.alpaca_client import AlpacaDevice
from robofast.devices.apc_pdu import OFF, ON, APCPDUSim, Credentials
from robofast.devices.pdu_server import PDUConfig, PDUServer
from robofast.devices.pwi_server import PWIServer
from robofast.devices.pwi_sim import PWISim
from robofast.recovery import DevicePolicy, PDUSwitch, RecoveryLadder
from robofast.testing.fakes import FakePWI, FakeTelescope
from tests.core.test_pwi_recovery import PORT1, climb, no_sleep, pwi2_config, telescope

ROOT = Path(__file__).resolve().parents[2]
REMOTE = ROOT / "sites/minerva/remote"

#: Short waits for the simulator tests (no_sleep caps every sleep anyway).
FAST = {
    "verify_timeout": 1.0,
    "step_timeout": 20.0,
    "home_timeout": 20.0,
    "mount_connect_timeout": 2.0,
    "fault_still_time": 0.2,
}


@pytest.fixture
def pwi2():
    """A PWI2 simulator (ready, homed, the port-1 model loaded) and the PWI
    server over it (as tests/core/test_pwi_recovery.py's)."""
    made: list = []

    def build(**kw):
        sim = PWISim(
            "pwi2", slew_rate=20.0, home_time=0.3, m3_time=0.3, ready=True, homed=True,
            model_file=PORT1,
        ).start()  # fmt: skip
        made.append(sim)
        server = PWIServer(pwi2_config(sim.port, **kw)).start()
        made.append(server)
        return sim, server

    yield build
    for x in reversed(made):
        x.stop()


class NoPDU:
    """A PDU that must not be used."""

    def __init__(self, address: str) -> None:
        self.address = address

    async def cycle(self, switch: int, action: str = "PowerCycle") -> None:
        raise AssertionError("power-cycled")

    async def off(self, switch: int) -> None:
        raise AssertionError("power-cycled")

    async def on(self, switch: int) -> None:
        raise AssertionError("power-cycled")


def _cmds(sim) -> list[str]:
    return [c.split("&")[0] for c in sim.model.commands if not c.startswith("mount:setmodel")]


def _ladder(policy: dict, events: list) -> RecoveryLadder:
    return RecoveryLadder(
        "t2",
        {"telescope": DevicePolicy.from_dict(policy)},
        pdu=NoPDU,
        sleep=no_sleep,
        event=lambda what, **kw: events.append((what, kw)),
    )


# -- on the PWI2 simulator, through robofast's PWI server ---------------------------------


async def test_a_drive_fault_is_cleared_by_reenable_without_a_power_cycle(pwi2):
    """An altitude drive fault (29606) that faults again on the first
    enable and clears on the next: the reenable rung (AbortSlew, still,
    MotorsDisable, MountDisconnect, MountConnect, MotorsEnable, retried)
    recovers it, and the panel is never cycled."""
    sim, server = pwi2()
    m = sim.model
    m.drive_fault()
    m.enable_faults = 1
    owner, grant = telescope(server)
    events: list = []
    ladder = _ladder(
        {
            **FAST,
            "steps": ["reenable", "home", "powercycle"],
            "powercycle": {"pdu": "127.0.0.1:1", "switch": 1},
        },
        events,
    )
    res = await climb(ladder, owner, grant)
    assert res.tried == [("reenable", "ok")], res.tried
    assert m.connected and all(m.enabled) and not m.motor_errors and m.homed
    cmds = _cmds(sim)
    i = cmds.index("mount:disable")
    assert cmds[i:] == [
        "mount:disable",
        "mount:disconnect",
        "mount:connect",
        "mount:enable",  # faults again (29606)
        "mount:disable",
        "mount:enable",
    ]
    assert [f for _, f in m.enables] == [True, False]
    whats = [w for w, _ in events]
    assert "recovery_reenable" in whats and "recovery_enable_failed" in whats
    assert not any(w.startswith("recovery_power") for w in whats)


async def test_minerva_ladder_reconnect_cannot_clear_a_latched_fault_reenable_does(pwi2):
    """MINERVA's example ladder (t2_recovery.example.json): a drive fault
    that only a disconnect clears. reconnect's enables (three, MotorsDisable
    between) fault again; reenable disconnects and recovers; no cycle."""
    sim, server = pwi2()
    m = sim.model
    m.latch_faults = True
    m.drive_fault()
    owner, grant = telescope(server)
    pol = json.loads((REMOTE / "t2_recovery.example.json").read_text())["telescope"]
    assert pol["steps"][:2] == ["reconnect", "reenable"]
    events: list = []
    ladder = _ladder({**pol, **FAST}, events)
    res = await climb(ladder, owner, grant)
    assert res.tried[0][0] == "reconnect" and "not enabled after 3 MotorsEnable" in res.tried[0][1]
    assert res.tried[1] == ("reenable", "ok"), res.tried
    assert [f for _, f in m.enables] == [True, True, True, False]
    assert all(m.enabled) and not m.motor_errors


async def test_reconnect_enables_one_disabled_axis(pwi2):
    """One axis disabled, the other enabled (PWI connected): the reconnect
    rung enables it (it used to be left alone unless both were disabled)."""
    sim, server = pwi2()
    m = sim.model
    with m.lock:
        m.enabled = [True, False]
    owner, grant = telescope(server)
    events: list = []
    res = await climb(_ladder({**FAST, "steps": ["reconnect"]}, events), owner, grant)
    assert res.tried == [("reconnect", "ok")]
    assert all(m.enabled) and "mount:enable" in _cmds(sim)
    assert "mount:connect" not in _cmds(sim)


async def test_reenable_is_skipped_on_a_healthy_mount(pwi2):
    sim, server = pwi2()
    owner, grant = telescope(server)
    events: list = []
    res = await climb(_ladder({**FAST, "steps": ["reenable"]}, events), owner, grant)
    assert res.tried[0][1].startswith("skipped: both axes are enabled")
    assert "mount:disconnect" not in _cmds(sim)


async def test_an_axis_lost_mid_home_is_enabled_again_and_homed(pwi2):
    """Legacy home(): "Motors no longer enabled; reinitializing.
    Commutation problem?" -- an axis dropping during the home is enabled
    again, once, and the home sent again."""
    sim, server = pwi2()
    m = sim.model
    with m.lock:
        m.axes_homed = [False, False]
        m.home_time = 0.6
        m.home_drops = 1
    owner, grant = telescope(server)
    events: list = []
    res = await climb(_ladder({**FAST, "steps": ["home"]}, events), owner, grant)
    assert res.tried == [("home", "ok")], res.tried
    assert m.homed and all(m.enabled)
    cmds = _cmds(sim)
    first = cmds.index("mount:findhome")
    assert cmds[first:].count("mount:findhome") == 2
    assert "mount:enable" in cmds[first:]
    assert [w for w, _ in events].count("recovery_home_dropped") == 1


async def test_the_pwi_server_refuses_a_disconnect_while_tracking(pwi2):
    sim, server = pwi2()
    dev = AlpacaDevice(server.address, "telescope")
    await dev.connect(timeout=5)
    try:
        with sim.model.lock:
            sim.model.set_tracking(True)
        with pytest.raises(Exception, match="tracking"):
            await dev.call("Action", "MountDisconnect", "", timeout=5)
        with sim.model.lock:
            sim.model.set_tracking(False)
        await dev.call("Action", "MountDisconnect", "", timeout=5)
        assert not sim.model.connected
    finally:
        await dev.aclose()


# -- off_time: the PDU server's PowerOff and PowerOn --------------------------------------


@pytest.fixture
async def pdu():
    """The PDU server with t2_pdu.json's outlets on the APC simulator; every
    SET recorded with the test's clock."""
    clock = [0.0]
    sets: list[tuple[float, int, int]] = []
    creds = Credentials("r", "w")
    d = json.loads((REMOTE / "t2_pdu.json").read_text())
    names = [o["name"] for o in d["outlets"]] + ["empty8"]
    sim = await APCPDUSim(
        creds, names, reboot_delay=0.05, on_set=lambda o, v: sets.append((clock[0], o, v))
    ).start()
    d.update(
        listen="127.0.0.1:0",
        pdu={"host": "127.0.0.1", "port": sim.port, "timeout": 0.5},
        allow_hardware=False,
        max_off_time=1.0,
    )
    d.pop("credentials")
    server = PDUServer(PDUConfig.from_dict(d), credentials=creds).start()
    yield server, sets, clock
    sim.close()
    server.stop()


async def test_off_time_switches_off_then_on_after_it(pdu):
    """``powercycle.off_time``: PowerOff, off_time s, PowerOn (legacy kept
    the panel off 60 s; the APC's reboot ~25 s), then boot_time."""
    server, sets, clock = pdu
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)
        clock[0] += s
        await asyncio.sleep(0)

    tel = FakeTelescope()  # not a PWI server: it only has to answer
    ladder = RecoveryLadder(
        "t2",
        {
            "telescope": DevicePolicy.from_dict(
                {
                    "steps": ["powercycle"],
                    "powercycle": {"pdu": server.address, "switch": 1, "boot_time": 60},
                    "verify_timeout": 1.0,
                }
            )
        },
        pdu=lambda a: PDUSwitch(a, timeout=5),
        sleep=sleep,
    )
    res = await _climb(tel, ladder)
    assert res.tried == [("powercycle", "ok")]
    panel = [(t, v) for t, o, v in sets if o == 2]
    assert panel == [(0.0, OFF), (60.0, ON)]  # off_time's default: 60 s
    assert slept[:2] == [60.0, 60.0]  # off_time, then boot_time


async def test_power_off_keeps_the_pdu_servers_guards(pdu):
    server, sets, _ = pdu
    dev = AlpacaDevice(server.address, "switch", 0)
    await dev.connect(timeout=5)
    try:
        with pytest.raises(Exception, match="may not be power-cycled"):
            await dev.call("Action", "PowerOff", "0", timeout=5)  # not a cycle outlet
        await dev.call("Action", "PowerOff", "1", timeout=5)
        await dev.call("Action", "PowerOn", "1", timeout=5)
        with pytest.raises(Exception, match="cycled"):
            await dev.call("Action", "PowerOff", "1", timeout=5)  # min_cycle_interval
        # An outlet left off (no PowerOn) is switched on by the server itself.
        await dev.call("Action", "PowerOff", "2", timeout=5)
        t0 = time.monotonic()
        while not any(o == 3 and v == ON for _, o, v in sets):
            assert time.monotonic() - t0 < 5.0, sets
            await asyncio.sleep(0.05)
    finally:
        await dev.aclose()


# -- T2 2026-12-04 replayed on a virtual clock ---------------------------------------------


class Hooks:
    """pwi_stop / pwi_start hooks, stamped."""

    def __init__(self) -> None:
        self.runs: list[tuple[float, str]] = []

    async def __call__(self, hook: dict, timeout: float) -> str:
        self.runs.append((time.monotonic(), hook["command"][-1]))
        return "ok"


class FakePanel:
    """The telescope's PDU: the controller loses power at the Off and comes
    back at the On (or the reboot)."""

    def __init__(self, pwi: FakePWI) -> None:
        self.pwi = pwi
        self.log: list[tuple[float, str]] = []

    def __call__(self, address: str) -> FakePanel:
        return self

    async def off(self, switch: int) -> None:
        self.log.append((time.monotonic(), "off"))
        with self.pwi.model.lock:
            self.pwi.model.disconnect()

    async def on(self, switch: int) -> None:
        self.log.append((time.monotonic(), "on"))
        with self.pwi.model.lock:
            self.pwi.model.power_cycle()

    async def cycle(self, switch: int, action: str = "PowerCycle") -> None:
        await self.off(switch)
        await asyncio.sleep(25.0)  # an APC's reboot delay
        await self.on(switch)


def _t2_after_its_panel_cycle(
    model_time: float = 12.0, **policy
) -> tuple[FakeTelescope, FakePanel, Hooks, RecoveryLadder]:
    """T2's mount after 12-04: commutation fails on an enable less than
    8 s after the controller powered on or PWI connected to it, and the PWI
    server's setmodel is in flight for ``model_time`` s after each
    MountConnect (still in flight 7 s after it on 12-04). Its
    ladder: the telescope's own power cycle with the shipped waits."""
    tel = FakeTelescope()
    tel.pwi = FakePWI(model_time=model_time)
    m = tel.pwi.model
    m.commutation_settle = 8.0
    m.drop_controller()  # the controller is lost: only its power brings it back
    tel._parked = True
    hooks, panel = Hooks(), FakePanel(tel.pwi)
    pol = {
        "steps": ["powercycle"],
        "powercycle": {
            "pdu": "127.0.0.1:1",
            "switch": 1,
            "requires_pwi_stop": True,
            "pwi_stop": {"command": ["pwi", "stop"]},
            "pwi_start": {"command": ["pwi", "start"]},
        },
        **policy,
    }
    ladder = RecoveryLadder("t2", {"telescope": DevicePolicy.from_dict(pol)}, pdu=panel, hook=hooks)
    return tel, panel, hooks, ladder


async def _climb(tel: FakeTelescope, ladder: RecoveryLadder):
    async def others(device: str, member: str):
        return {"CameraState": 0, "CCDTemperature": 10.0}[member]

    return await ladder.recover(
        "telescope", reconnect=lambda: None, probe=tel.get, call=tel.call, others=others
    )


@pytest.mark.virtual_time
async def test_t2_1204_the_shipped_waits_commutate_on_the_first_enable():
    tel, panel, hooks, ladder = _t2_after_its_panel_cycle()
    res = await _climb(tel, ladder)
    assert res.tried == [("powercycle", "ok")], res.tried
    m = tel.pwi.model
    assert m.homed and all(m.enabled)
    acts = tel.pwi.actions
    (t_off, _), (t_on, _) = panel.log
    t_start = next(t for t, h in hooks.runs if h == "start")
    t_conn = next(t for t, a in acts if a == "MountConnect")
    t_en = next(t for t, a in acts if a == "MotorsEnable")
    assert t_on - t_off == pytest.approx(60.0, abs=0.01)  # off_time (legacy line 2106)
    assert t_start - t_on >= 60.0  # boot_time
    assert t_conn - t_start >= 10.0  # pwi_start's settle (legacy 2166)
    assert t_en - t_conn >= 12.0  # connect_settle (10 s, legacy 227), and the setmodel (12 s)
    assert t_en - t_on >= 8.0
    assert [f for _, f in m.enables] == [False]  # commutated at once: no fault
    assert any(a == "FindHome" for _, a in acts)


@pytest.mark.virtual_time
async def test_t2_1204_enabling_right_after_the_connect_faults():
    """The teeth: without the waits (what robofast did on 12-04: enable as
    soon as PWI reports the mount connected), the enable faults 29606 and,
    with one attempt, the cycle does not bring the mount back."""
    tel, _panel, _hooks, ladder = _t2_after_its_panel_cycle(
        model_time=0.0, connect_settle=0, enable_attempts=1, verify_timeout=5
    )
    ladder.policies["telescope"].powercycle["pwi_start"]["settle"] = 0
    res = await _climb(tel, ladder)
    assert not res.recovered
    m = tel.pwi.model
    assert [f for _, f in m.enables] == [True] and m.motor_errors["alt"][0] == 29606


@pytest.mark.virtual_time
async def test_an_enable_that_does_not_take_is_retried_after_the_retry_delay():
    """enable_settle (5.25 s, legacy 234) after each MotorsEnable, then
    MotorsDisable and enable_retry_delay (5 s, legacy 841) before the next."""
    tel = FakeTelescope()
    tel.pwi = FakePWI()
    m = tel.pwi.model
    m.drive_fault()
    m.enable_faults = 2
    ladder = RecoveryLadder("t2", {"telescope": DevicePolicy(steps=["reconnect"])})
    res = await ladder.recover("telescope", reconnect=lambda: None, probe=tel.get, call=tel.call)
    assert res.tried == [("reconnect", "ok")]
    acts = [(t, a) for t, a in tel.pwi.actions if a.startswith("Motors")]
    assert [a for _, a in acts] == [
        "MotorsEnable",
        "MotorsDisable",
        "MotorsEnable",
        "MotorsDisable",
        "MotorsEnable",
    ]
    assert acts[1][0] - acts[0][0] >= 5.25
    assert acts[2][0] - acts[1][0] >= 5.0
    assert [f for _, f in m.enables] == [True, True, False]


def test_the_waits_are_validated():
    with pytest.raises(ValueError, match="connect_settle"):
        DevicePolicy(connect_settle=-1)
    with pytest.raises(ValueError, match="enable_attempts"):
        DevicePolicy(enable_attempts=0)
    with pytest.raises(ValueError, match="off_time"):
        DevicePolicy(powercycle={"pdu": "x", "switch": 1, "off_time": 0})
    DevicePolicy(powercycle={"pdu": "x", "switch": 1, "off_time": None})
    with pytest.raises(ValueError, match="telescope step"):
        RecoveryLadder("t1", {"camera": DevicePolicy(steps=["reenable"])})
