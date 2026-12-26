"""The recovery ladder (robofast/recovery.py, docs/recovery.md): rungs,
escalation, the power-cycle guards, bounds, and the sequencer using it --
with fakes and, for the power cycle, the PDU server on its simulator."""

from __future__ import annotations

import asyncio
import sys

import pytest

from robofast.devices.apc_pdu import APCPDUSim, Credentials
from robofast.devices.pdu_server import PDUConfig, PDUServer
from robofast.recovery import DevicePolicy, PDUSwitch, RecoveryLadder
from robofast.sequencer_service import snapshot
from robofast.testing.checks import wait_until
from robofast.testing.fakes import FakeCamera, FakeDeviceError

OK_HOOK = {"command": [sys.executable, "-c", "print('restarted')"]}


class Device:
    """A device that fails until ``fixed_by`` happens."""

    def __init__(self, fixed_by: str | None = None, **state) -> None:
        self.fixed_by = fixed_by
        self.broken = True
        self.reconnects = 0
        self.state = {"AtPark": True, "CameraState": 0, "CCDTemperature": 10.0, **state}

    def event(self, what: str) -> None:
        if what == self.fixed_by:
            self.broken = False

    def reconnect(self) -> None:
        self.reconnects += 1
        self.event("reconnect")

    async def probe(self, member: str):
        if self.broken:
            raise FakeDeviceError("no answer")
        return self.state.get(member, 0)


class FakePDU:
    def __init__(self, device: Device | None = None) -> None:
        self.cycled: list[int] = []
        self.actions: list[str] = []
        self.device = device

    def __call__(self, address: str) -> FakePDU:
        return self

    async def off(self, switch: int) -> None:  # off_time: the cycle, as one
        await self.cycle(switch)

    async def on(self, switch: int) -> None:
        pass

    async def cycle(self, switch: int, action: str = "PowerCycle") -> None:
        self.cycled.append(switch)
        self.actions.append(action)
        if self.device is not None:
            self.device.event("powercycle")


async def no_sleep(s: float) -> None:
    await asyncio.sleep(0)


def ladder(policy: dict, *, pdu=None, hook=None, clock=None, alarms=None):
    kw = {"pdu": pdu or FakePDU(), "sleep": no_sleep}
    if hook is not None:
        kw["hook"] = hook
    if clock is not None:
        kw["clock"] = clock
    return RecoveryLadder(
        "t1",
        {"camera": DevicePolicy.from_dict(policy)},
        alarm=(alarms.append if alarms is not None else None),
        **kw,
    )


FULL = {
    "steps": ["reconnect", "restart", "powercycle"],
    "restart": OK_HOOK,
    "powercycle": {"pdu": "127.0.0.1:1", "switch": 0, "boot_time": 1},
    "verify_timeout": 0.05,
    "step_timeout": 10,
}


async def test_reconnect_is_enough():
    dev = Device(fixed_by="reconnect")
    alarms: list[str] = []
    r = await ladder(FULL, alarms=alarms).recover(
        "camera", reconnect=dev.reconnect, probe=dev.probe
    )
    assert r.recovered and r.tried == [("reconnect", "ok")] and not r.exhausted
    assert alarms == ["t1 camera: recovered by reconnect"]


async def test_restart_hook_runs_a_command():
    dev = Device()
    seen = []

    async def hook(h, timeout):
        seen.append(h)
        dev.broken = False
        return "ok"

    r = await ladder(FULL, hook=hook).recover("camera", reconnect=dev.reconnect, probe=dev.probe)
    assert [s for s, _ in r.tried] == ["reconnect", "restart"] and r.recovered
    assert seen == [OK_HOOK]
    # The default hook really runs the command (and a failing one is an error).
    from robofast.recovery import run_hook

    assert await run_hook(OK_HOOK, 10) == "restarted"
    with pytest.raises(RuntimeError, match="exited 3"):
        await run_hook({"command": [sys.executable, "-c", "raise SystemExit(3)"]}, 10)
    with pytest.raises(RuntimeError, match="timed out"):
        await run_hook({"command": [sys.executable, "-c", "import time; time.sleep(5)"]}, 0.2)


async def test_power_cycle_then_an_unproven_repeat_escalates_then_proven_resets():
    dev = Device(fixed_by="powercycle")
    pdu = FakePDU(dev)
    t = [0.0]
    lad = ladder(FULL, pdu=pdu, clock=lambda: t[0])

    async def failing_hook(h, timeout):
        raise RuntimeError("the vendor software would not start")

    lad.hook = failing_hook

    async def read(device, member):
        return {"AtPark": True, "CameraState": 0}[member]

    r = await lad.recover("camera", reconnect=dev.reconnect, probe=dev.probe, others=read)
    assert [o.split(":")[0] for _, o in r.tried] == ["failed", "failed", "ok"] and r.recovered
    assert pdu.cycled == [0] and pdu.actions == ["PowerCycle"]  # robofast's PDU server's
    # It fails again before proving itself (JDE 2026-12-26): every rung has
    # run since, none held: exhausted at once, the climb so far reported.
    dev.broken = True
    t[0] = 100.0
    r = await lad.recover("camera", reconnect=dev.reconnect, probe=dev.probe, others=read)
    assert r.exhausted and not r.recovered and pdu.cycled == [0]
    assert [s for s, _ in r.tried] == ["reconnect", "restart", "powercycle"]
    # Even hours later: only a science step proves it, not time.
    t[0] = 100.0 + 7200.0
    r = await lad.recover("camera", reconnect=dev.reconnect, probe=dev.probe, others=read)
    assert r.exhausted and pdu.cycled == [0]
    # Proven (it did a science step): from the bottom again (but the night's
    # one power cycle is used up).
    assert lad.proven("camera") == ["camera"] and lad.proven() == []
    r = await lad.recover("camera", reconnect=dev.reconnect, probe=dev.probe, others=read)
    assert [s for s, _ in r.tried] == ["reconnect", "restart", "powercycle"]
    assert "already power-cycled 1 time(s) tonight" in r.tried[-1][1] and r.exhausted


async def test_a_rung_that_worked_is_provisional_until_proven():
    """JDE 2026-12-26 (MINERVA T4 n20261224/25): reconnect read a healthy
    mount, the fault came back, and the restart rung never ran. A rung that
    worked holds only once the device completes a science step; until then a
    repeat climbs on, whatever the time, and escalates when none is left."""
    dev = Device(fixed_by="reconnect")
    events: list[tuple[str, dict]] = []
    t = [0.0]
    lad = ladder(FULL, clock=lambda: t[0])
    lad.event = lambda what, **kw: events.append((what, kw))
    seen = []

    async def hook(h, timeout):
        seen.append(h)
        dev.broken = False
        return "ok"

    lad.hook = hook
    r = await lad.recover("camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked)
    assert r.recovered and r.tried == [("reconnect", "ok")]
    # Back before a science step, two hours later (past escalate_window): the
    # next rung, not reconnect again.
    dev.broken, t[0] = True, 7200.0
    r = await lad.recover("camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked)
    assert r.recovered and [s for s, _ in r.tried] == ["restart"] and seen == [OK_HOOK]
    # Proven: the next fault starts from the bottom again.
    assert lad.proven() == ["camera"] and lad.climb == {}
    assert (
        "recovery_proven",
        {"device": "camera", "tried": ["reconnect: ok", "restart: ok"]},
    ) in events
    dev.broken = True
    r = await lad.recover("camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked)
    assert r.tried == [("reconnect", "ok")]
    # Not proven this time: restart, then the power cycle, then no rung left.
    lad.pdu = pdu = FakePDU(dev)
    for want in (["restart"], ["powercycle"]):
        dev.broken = True
        r = await lad.recover("camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked)
        assert [s for s, _ in r.tried] == want and r.recovered
    dev.broken = True
    r = await lad.recover("camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked)
    assert r.exhausted and not r.recovered and pdu.cycled == [0]
    assert [s for s, _ in r.tried] == ["reconnect", "restart", "powercycle"]
    assert events[-1][0] == "recovery_unproven"


async def test_the_guider_keeps_the_time_rule():
    """Clouds look like a guider that stops guiding, and nothing proves it
    under them (fault nights, I16): its ladder still resets after a quiet
    escalate_window and reruns its top rung, never exhausted by a repeat."""
    dev = Device(fixed_by="reconnect")
    t = [0.0]
    lad = RecoveryLadder(
        "t1",
        {"guider": DevicePolicy.from_dict({"steps": ["reconnect"], "verify_timeout": 0.05})},
        sleep=no_sleep,
        clock=lambda: t[0],
    )
    for when in (0.0, 60.0, 120.0, 4000.0):
        dev.broken, t[0] = True, when
        r = await lad.recover("guider", reconnect=dev.reconnect, probe=dev.probe)
        assert r.recovered and r.tried == [("reconnect", "ok")], when


async def test_regression_20261217_repeat_fault_after_top_rung_climbs_to_it_again():
    """MINERVA T4 2026-12-18 07:38 UTC and the guiders 2026-12-17 01:39 UTC: a
    device fails again within escalate_window after its top rung (the power
    cycle) brought it back. The ladder used to start above the top rung, run
    nothing and report itself exhausted with no rung tried, and the telescope
    gave up for the night. Now a recheck of a device already escalated
    (``again``: sitting out) starts at the rung that worked, and the
    power-cycle guards are the brake; a repeat in the night's science before
    the device proves itself escalates instead (JDE 2026-12-26,
    test_a_rung_that_worked_is_provisional_until_proven)."""
    dev = Device(fixed_by="powercycle")
    pdu = FakePDU(dev)
    t = [0.0]
    policy = {**FULL, "max_powercycles": None, "min_interval": 600}
    lad = ladder(policy, pdu=pdu, clock=lambda: t[0])

    async def failing_hook(h, timeout):
        raise RuntimeError("the vendor software would not start")

    lad.hook = failing_hook
    r = await lad.recover(
        "camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked, again=True
    )
    assert r.recovered and r.tried[-1] == ("powercycle", "ok")
    # Again 20 min later (inside escalate_window, past min_interval): the power
    # cycle runs again, without the rungs below it.
    dev.broken = True
    t[0] = 1200.0
    r = await lad.recover(
        "camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked, again=True
    )
    assert r.recovered and not r.exhausted and r.tried == [("powercycle", "ok")]
    assert pdu.cycled == [0, 0]
    # Again 5 min later: min_interval refuses the cycle. Exhausted, but by a
    # rung that ran and said why (never tried=[]).
    dev.broken = True
    t[0] = 1500.0
    r = await lad.recover(
        "camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked, again=True
    )
    assert r.exhausted and [s for s, _ in r.tried] == ["powercycle"]
    assert "power-cycled 300 s ago" in r.tried[0][1] and pdu.cycled == [0, 0]
    # A failed climb does not move the start: the next fault (past
    # min_interval) is the power cycle again, which brings it back.
    t[0] = 2500.0
    r = await lad.recover(
        "camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked, again=True
    )
    assert r.recovered and r.tried == [("powercycle", "ok")]


async def test_regression_20261217_a_failed_climb_still_runs_the_top_rung_next_time():
    """A recheck (``again``) after an exhausted climb, within escalate_window,
    runs the top rung again (the old ladder ran nothing and was exhausted at once);
    a lower rung that worked but did not hold is still climbed past."""
    dev = Device()
    clock = Ticking()  # failing verifies run out their deadlines
    hook_ok = [False]

    async def hook(h, timeout):
        if not hook_ok[0]:
            raise RuntimeError("the vendor software would not start")
        dev.broken = False
        return "ok"

    policy = {**FULL, "max_powercycles": None, "min_interval": 600}
    pdu = FakePDU()
    lad = ladder(policy, pdu=pdu, hook=hook, clock=clock)
    r = await lad.recover(
        "camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked, again=True
    )
    assert r.exhausted and [s for s, _ in r.tried] == ["reconnect", "restart", "powercycle"]
    clock.t += 700  # within escalate_window, past min_interval
    hook_ok[0] = True
    r = await lad.recover(
        "camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked, again=True
    )
    assert [s for s, _ in r.tried] == ["powercycle"] and r.exhausted
    assert r.tried[0][1].startswith("failed")
    assert pdu.cycled == [0, 0]
    # A quiet escalate_window: from the bottom again, and the restart helps.
    clock.t += 3700  # a quiet escalate_window
    r = await lad.recover(
        "camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked, again=True
    )
    assert [s for s, _ in r.tried] == ["reconnect", "restart"] and r.recovered
    # It did not hold: the next fault starts one rung higher.
    dev.broken = True
    clock.t += 700
    r = await lad.recover(
        "camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked, again=True
    )
    assert [s for s, _ in r.tried] == ["powercycle"]


# -- power cycles in a row (JDE 2026-12-05) ---------------------------------------------


class Ticking:
    """A clock that advances ``step`` s at every read (verify deadlines expire)."""

    def __init__(self, step: float = 0.01) -> None:
        self.t = 0.0
        self.step = step

    def __call__(self) -> float:
        self.t += self.step
        return self.t


class CycledDevice(Device):
    """Comes back after its ``good``-th power cycles (1-based), else stays dead."""

    def __init__(self, good: set[int] = frozenset()) -> None:
        super().__init__(fixed_by=None)
        self.good = set(good)
        self.cycles = 0

    def event(self, what: str) -> None:
        if what == "powercycle":
            self.cycles += 1
            self.broken = self.cycles not in self.good


async def _parked(device, member):
    return {"AtPark": True, "CameraState": 0, "CCDTemperature": 10.0}[member]


def cycle_ladder(dev, clock, **policy):
    events: list[tuple[str, dict]] = []
    alarms: list[str] = []
    pdu = FakePDU(dev)
    pol = {**FULL, "steps": ["powercycle"], "min_interval": 1800, **policy}
    lad = RecoveryLadder(
        "t1",
        {"camera": DevicePolicy.from_dict(pol)},
        pdu=pdu,
        sleep=no_sleep,
        clock=clock,
        alarm=alarms.append,
        event=lambda what, **kw: events.append((what, kw)),
    )
    return lad, pdu, events, alarms


async def _climb(lad, dev, *, again=False):
    return await asyncio.wait_for(
        lad.recover(
            "camera", reconnect=dev.reconnect, probe=dev.probe, others=_parked, again=again
        ),
        5,
    )


async def test_no_nightly_cap_with_max_powercycles_null():
    dev = CycledDevice(good=set(range(1, 10)))
    clock = Ticking()
    lad, pdu, _, _ = cycle_ladder(dev, clock, max_powercycles=None)
    for _ in range(5):
        clock.t += 4000  # past escalate_window and min_interval
        assert (await _climb(lad, dev)).recovered
        lad.proven("camera")  # it did a science step: the cycle held
        dev.broken = True
    assert pdu.cycled == [0] * 5
    # The default (1) still caps the night.
    dev2 = CycledDevice(good={1, 2})
    clock2 = Ticking()
    lad2, pdu2, _, _ = cycle_ladder(dev2, clock2)
    assert (await _climb(lad2, dev2)).recovered
    lad2.proven("camera")
    dev2.broken = True
    clock2.t += 4000
    r = await _climb(lad2, dev2)
    assert not r.recovered and "already power-cycled 1 time(s)" in r.tried[-1][1]
    assert pdu2.cycled == [0]


async def test_three_failed_cycles_in_one_climb_then_refused():
    dev = CycledDevice()  # never comes back
    clock = Ticking()
    lad, pdu, events, alarms = cycle_ladder(
        dev, clock, max_powercycles=None, max_failed_powercycles=3, powercycle_attempts=5
    )
    saved: list[int] = []
    lad.on_failed_cycles = lambda kind, n: saved.append(n)
    r = await _climb(lad, dev)
    # Stopped at the limit (3), not at powercycle_attempts (5).
    assert pdu.cycled == [0, 0, 0] and r.exhausted and not r.recovered
    assert "3 power cycles in a row did not bring it back" in r.tried[-1][1]
    attempts = [kw["attempt"] for what, kw in events if what == "recovery_powercycle"]
    assert attempts == [1, 2, 3]
    assert [kw["in_a_row"] for w, kw in events if w == "recovery_powercycle_failed"] == [1, 2, 3]
    assert [w for w, _ in events].count("recovery_powercycle_limit") == 1
    assert any("no more power cycles tonight" in a for a in alarms)
    assert saved == [1, 2, 3] and lad.failed_cycles["camera"] == 3
    # Later in the night the rung refuses without switching anything.
    clock.t += 10_000
    r = await _climb(lad, dev)
    assert "3 power cycles in a row did not bring it back" in r.tried[-1][1]
    assert pdu.cycled == [0, 0, 0]


async def test_a_cycle_that_brings_the_device_back_resets_the_count():
    dev = CycledDevice(good={3, 6})
    clock = Ticking()
    lad, pdu, _, _ = cycle_ladder(
        dev, clock, max_powercycles=None, max_failed_powercycles=3, powercycle_attempts=1
    )
    saved: list[int] = []
    lad.on_failed_cycles = lambda kind, n: saved.append(n)
    for _ in range(2):
        clock.t += 4000
        assert not (await _climb(lad, dev, again=True)).recovered
    clock.t += 4000
    assert (await _climb(lad, dev, again=True)).recovered  # the third cycle helps
    assert saved == [1, 2, 0] and lad.failed_cycles["camera"] == 0
    dev.broken = True
    for _ in range(2):  # two more failures: 2 in a row, not 4
        clock.t += 4000
        assert not (await _climb(lad, dev, again=True)).recovered
    assert lad.failed_cycles["camera"] == 2 and len(pdu.cycled) == 5
    clock.t += 4000
    assert (await _climb(lad, dev, again=True)).recovered  # cycle 6: not refused, and it helps
    assert len(pdu.cycled) == 6 and saved[-1] == 0


async def test_the_failed_count_survives_a_new_ladder_through_the_night_state(tmp_path):
    from datetime import UTC, datetime

    from robofast.night_state import NightState

    when = datetime(2026, 12, 6, 3, 0, tzinfo=UTC)
    ns = NightState(tmp_path / "ns.json", lambda t: "n20261205", lambda: when).load()
    dev = CycledDevice()
    clock = Ticking()
    policy = {"max_powercycles": None, "max_failed_powercycles": 3, "powercycle_attempts": 2}
    lad, pdu, _, _ = cycle_ladder(dev, clock, **policy)

    def keep(kind, n):  # as the sequencer's _night_failed_cycles
        ns.telescope("t1").failed_powercycles[kind] = n
        ns.save()

    lad.on_failed_cycles = keep
    assert not (await _climb(lad, dev)).recovered
    assert pdu.cycled == [0, 0]
    # A new run of the night (a restart): a fresh ladder from the file.
    again = NightState(tmp_path / "ns.json", lambda t: "n20261205", lambda: when).load()
    assert again.telescopes["t1"].failed_powercycles == {"camera": 2}
    lad2, pdu2, _, _ = cycle_ladder(dev, Ticking(), **policy)
    for kind, n in again.telescopes["t1"].failed_powercycles.items():
        lad2.restore_failed_cycles(kind, n)
    r = await _climb(lad2, dev)
    # One more failed cycle reaches 3: the second attempt is not made.
    assert pdu2.cycled == [0] and "3 power cycles in a row" in r.tried[-1][1]


async def test_min_interval_is_between_climbs_not_between_attempts():
    dev = CycledDevice(good={2, 4})
    clock = Ticking()
    lad, pdu, _, _ = cycle_ladder(
        dev, clock, max_powercycles=None, powercycle_attempts=2, escalate_window=1
    )
    r = await _climb(lad, dev)
    assert r.recovered and pdu.cycled == [0, 0]  # the second attempt at once
    lad.proven("camera")
    dev.broken = True
    clock.t += 100  # a new climb 100 s later: min_interval (1800 s) holds
    r = await _climb(lad, dev)
    assert not r.recovered and "power-cycled 100 s ago" in r.tried[-1][1]
    assert pdu.cycled == [0, 0]


async def test_a_refused_attempt_ends_the_rung():
    """A guard refusing a later attempt (the camera started exposing) ends
    the rung: nothing more is switched and the refusal is not a failed cycle."""
    dev = CycledDevice()
    clock = Ticking()
    lad, pdu, _, _ = cycle_ladder(
        dev, clock, max_powercycles=None, max_failed_powercycles=5, powercycle_attempts=3
    )
    state = {"AtPark": True, "CameraState": 0, "CCDTemperature": 10.0}

    async def others(device, member):
        return state[member]

    orig = dev.event

    def event(what):
        orig(what)
        if what == "powercycle":
            state["AtPark"] = False  # someone unparked it after the first cycle

    dev.event = event
    r = await asyncio.wait_for(
        lad.recover("camera", reconnect=dev.reconnect, probe=dev.probe, others=others), 5
    )
    assert pdu.cycled == [0] and "not parked" in r.tried[-1][1]
    assert lad.failed_cycles["camera"] == 1


def test_powercycle_count_validation():
    for key, bad in [
        ("max_powercycles", 0),
        ("max_failed_powercycles", 0),
        ("powercycle_attempts", 0),
        ("powercycle_attempts", None),
        ("max_failed_powercycles", 1.5),
        ("max_powercycles", True),
    ]:
        with pytest.raises(ValueError, match=key):
            DevicePolicy.from_dict({key: bad})
    pol = DevicePolicy.from_dict({"max_powercycles": None, "max_failed_powercycles": 3})
    assert pol.max_powercycles is None and pol.powercycle_attempts == 1


@pytest.mark.parametrize(
    "others,why",
    [
        ({"AtPark": False}, "not parked"),
        ({"CameraState": 2}, "camera is not idle"),
        ({"CCDTemperature": -30.0}, "below -5"),
    ],
)
async def test_power_cycle_guards(others, why):
    dev = Device(fixed_by="powercycle")
    dev.kind = "focuser"
    pdu = FakePDU(dev)
    state = {"AtPark": True, "CameraState": 0, "CCDTemperature": 10.0, **others}

    async def read(device, member):
        return state[member]

    lad = RecoveryLadder(
        "t1",
        {"focuser": DevicePolicy.from_dict({**FULL, "steps": ["powercycle"],
                                             "camera_warm_above": -5.0})},
        pdu=pdu,
        sleep=no_sleep,
    )  # fmt: skip
    r = await lad.recover("focuser", reconnect=dev.reconnect, probe=dev.probe, others=read)
    assert r.exhausted and why in r.tried[0][1] and pdu.cycled == []


async def test_a_dead_camera_can_still_be_cycled_if_the_rest_is_safe():
    dev = Device(fixed_by="powercycle")

    async def read(device, member):
        return {"AtPark": True}[member]

    lad = ladder({**FULL, "steps": ["powercycle"], "camera_warm_above": -5.0}, pdu=FakePDU(dev))
    r = await lad.recover("camera", reconnect=dev.reconnect, probe=dev.probe, others=read)
    assert r.recovered


async def test_a_fenced_camera_read_still_stops_another_devices_cycle():
    """A camera that cannot answer counts as idle for another device's cycle
    (MINERVA dry run 2026-11-29), but a revoked grant is a fence, not a
    silent camera: the cycle is refused and nothing is switched."""
    from robofast.owner import GrantRevoked

    dev = Device(fixed_by="powercycle")
    dev.kind = "focuser"
    pdu = FakePDU(dev)

    async def read(device, member):
        if device == "camera":
            raise GrantRevoked("camera grant revoked")
        return {"AtPark": True}[member]

    lad = RecoveryLadder(
        "t1",
        {"focuser": DevicePolicy.from_dict({**FULL, "steps": ["powercycle"]})},
        pdu=pdu,
        sleep=no_sleep,
    )
    r = await lad.recover("focuser", reconnect=dev.reconnect, probe=dev.probe, others=read)
    assert not r.recovered and "grant revoked" in r.tried[0][1] and pdu.cycled == []


async def test_every_step_is_bounded():
    dev = Device()

    async def slow_hook(h, timeout):
        await asyncio.sleep(10)
        return ""

    lad = ladder({**FULL, "steps": ["restart"], "step_timeout": 0.1}, hook=slow_hook)
    r = await asyncio.wait_for(
        lad.recover("camera", reconnect=dev.reconnect, probe=dev.probe), timeout=3
    )
    assert r.exhausted and "TimeoutError" in r.tried[0][1]


def test_policy_validation():
    with pytest.raises(ValueError, match="steps"):
        DevicePolicy(steps=["pray"])
    with pytest.raises(ValueError, match="restart hook"):
        DevicePolicy(steps=["restart"])
    with pytest.raises(ValueError, match=r"powercycle\.pdu"):
        DevicePolicy(steps=["powercycle"])
    with pytest.raises(ValueError, match="unknown devices"):
        RecoveryLadder("t1", {"dome": DevicePolicy()})
    with pytest.raises(ValueError, match="unknown keys"):
        RecoveryLadder.from_config("t1", {"camera": {"stepz": []}})


# -- the PDU for real (simulated) ------------------------------------------------------------


async def test_power_cycle_through_the_pdu_server():
    creds = Credentials("r", "w")
    sim = await APCPDUSim(creds, ["cam", "x"], reboot_delay=0.05).start()
    cfg = PDUConfig.from_dict(
        {
            "listen": "127.0.0.1:0",
            "pdu": {"host": "127.0.0.1", "port": sim.port, "timeout": 0.5},
            "outlets": [{"outlet": 1, "name": "t1 camera", "writable": True, "cycle": True}],
        }
    )
    server = PDUServer(cfg, credentials=creds).start()
    try:
        dev = Device()
        lad = ladder(
            {
                **FULL,
                "steps": ["powercycle"],
                # The PDU's own reboot (off_time null).
                "powercycle": {"pdu": server.address, "switch": 0, "off_time": None},
            },
            pdu=lambda address: PDUSwitch(address, timeout=5),
        )

        async def probe(member):
            if not any(s == (1, 3) for s in sim.sets):
                raise FakeDeviceError("no power")
            return 0

        async def read(device, member):
            return {"AtPark": True, "CameraState": 0}[member]

        r = await lad.recover("camera", reconnect=dev.reconnect, probe=probe, others=read)
        assert r.recovered and sim.sets == [(1, 3)]
    finally:
        server.stop()
        sim.close()


# -- in the sequencer ------------------------------------------------------------------------


class FlakyCamera(FakeCamera):
    """Fails every call while ``broken``; a restart hook mends it."""

    broken = False

    async def _gate(self) -> None:
        await super()._gate()
        if self.broken:
            raise FakeDeviceError("camera driver crashed")


async def test_sequencer_climbs_the_ladder_and_observes_on(make_rig):
    rig = make_rig(exptime=0.05, count=3, telescopes=2, seq={"error_backoff": 0.1})
    cam = FlakyCamera()
    unit = rig.sequencer.units["t1"]
    from robofast.owner import DeviceOwner

    unit.camera = DeviceOwner("t1.camera", lambda: cam, rig.timeline, default_timeout=0.5)

    async def hook(h, timeout):
        cam.broken = False
        return "service restarted"

    unit.recovery = RecoveryLadder(
        "t1",
        {"camera": DevicePolicy.from_dict({**FULL, "steps": ["reconnect", "restart"]})},
        hook=hook,
        sleep=no_sleep,
    )
    await rig.start()
    await wait_until(lambda: cam.exposures_started >= 1, timeout=10)
    cam.broken = True
    await wait_until(lambda: rig.timeline.events("recovery_done"), timeout=20)
    [done] = rig.timeline.events("recovery_done")
    assert done.detail["recovered"] and done.detail["device"] == "camera"
    assert [t.split(":")[0] for t in done.detail["tried"]] == ["reconnect", "restart"]
    n = cam.exposures_started
    await wait_until(lambda: cam.exposures_started > n + 2, timeout=20)
    assert not unit.gave_up
    assert "t1 camera: recovered by restart" in unit.alarms
    assert (
        "t1 camera: recovered by restart" in snapshot(rig.sequencer)["telescopes"]["t1"]["alarms"]
    )


async def test_sequencer_sits_out_when_the_ladder_is_exhausted(make_rig):
    rig = make_rig(exptime=0.05, count=3, telescopes=2, seq={"error_backoff": 0.1})
    cam = FlakyCamera()
    unit = rig.sequencer.units["t1"]
    from robofast.owner import DeviceOwner

    unit.camera = DeviceOwner("t1.camera", lambda: cam, rig.timeline, default_timeout=0.5)
    unit.recovery = RecoveryLadder(
        "t1", {"camera": DevicePolicy(verify_timeout=0.05)}, sleep=no_sleep
    )
    await rig.start()
    await wait_until(lambda: cam.exposures_started >= 1, timeout=10)
    cam.broken = True
    await wait_until(lambda: unit.sitting_out is not None, timeout=20)
    [give] = rig.timeline.events("sitting_out")
    assert "recovery ladder exhausted" in give.detail["reason"]
    assert give.detail["errors"] == 1  # the ladder, not the error count
    assert not give.detail["readmit_required"] and not unit.gave_up
    assert any("recovery ladder exhausted" in a for a in unit.alarms)
    [inc] = rig.timeline.events("incident")
    assert "no agent configured" in inc.detail["summary"]
    # The other telescope observes on.
    t2 = rig.cams[1].exposures_started
    await wait_until(lambda: rig.cams[1].exposures_started > t2 + 1, timeout=20)


async def test_the_power_cycle_action_is_configurable():
    dev = Device(fixed_by="powercycle")
    pdu = FakePDU(dev)
    policy = {**FULL, "steps": ["powercycle"]}
    # The PDU's own reboot (off_time null), under another action name.
    policy["powercycle"] = {**FULL["powercycle"], "action": "CycleOutlet", "off_time": None}

    async def read(device, member):
        return {"AtPark": True, "CameraState": 0}[member]

    r = await ladder(policy, pdu=pdu).recover(
        "camera", reconnect=dev.reconnect, probe=dev.probe, others=read
    )
    assert r.recovered and pdu.actions == ["CycleOutlet"]
    with pytest.raises(ValueError, match=r"powercycle\.action"):
        DevicePolicy.from_dict({**policy, "powercycle": {**policy["powercycle"], "action": ""}})


# -- a camera sharing power with the mount (requires_pwi_stop) -------------------------------

PWI_CYCLE = {
    **FULL,
    "steps": ["powercycle"],
    "powercycle": {
        **FULL["powercycle"],
        "requires_pwi_stop": True,
        "pwi_stop": {"command": ["stop-pwi"]},
        "pwi_start": {"command": ["start-pwi"]},
    },
}


class FakeMount:
    """The telescope as a PWI server sees it after PWI is started again."""

    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.status = {"pwi": {"connected": False, "az_enabled": False, "alt_enabled": False}}

    def reconnect(self) -> None:
        self.order.append("mount reconnect")

    async def probe(self, member: str):
        return {"SupportedActions": ["Status"], "CanFindHome": False, "AtPark": True}[member]

    async def call(self, member: str, *args):
        if member == "Action" and args[0] == "Status":
            import json

            return json.dumps(self.status)
        self.order.append(f"{member} {args[0] if args else ''}".strip())
        if args and args[0] == "MountConnect":
            self.status["pwi"]["connected"] = True
        if args and args[0] == "MotorsEnable":
            self.status["pwi"]["az_enabled"] = self.status["pwi"]["alt_enabled"] = True


async def test_a_camera_sharing_power_with_the_mount_stops_and_starts_pwi():
    """Legacy imager.recover(): telescope shut down and PWI killed before a
    camera's power cycle, PWI started and the mount initialized after."""
    from robofast.recovery import MountAccess

    order: list[str] = []
    dev = Device(fixed_by="powercycle")

    class PDU(FakePDU):
        async def off(self, switch: int) -> None:  # off_time: the cycle, as one
            await self.cycle(switch)

        async def on(self, switch: int) -> None:
            pass

        async def cycle(self, switch, action="PowerCycle"):
            order.append("cycle")
            await super().cycle(switch, action)

    async def hook(h, timeout):
        order.append(h["command"][0])
        return "ok"

    mount = FakeMount(order)

    async def read(device, member):
        return {"AtPark": True, "CameraState": 0}[member]

    r = await ladder(PWI_CYCLE, pdu=PDU(dev), hook=hook).recover(
        "camera",
        reconnect=dev.reconnect,
        probe=dev.probe,
        others=read,
        mount=MountAccess(mount.reconnect, mount.probe, mount.call),
    )
    assert r.recovered
    assert order == [
        "stop-pwi",
        "cycle",
        "start-pwi",
        "mount reconnect",
        "Action MountConnect",
        "Action MotorsEnable",
    ]
    # Not parked: refused before PWI is touched.
    order.clear()

    async def unparked(device, member):
        return {"AtPark": False, "CameraState": 0}[member]

    r = await ladder(PWI_CYCLE, pdu=PDU(Device()), hook=hook).recover(
        "camera", reconnect=dev.reconnect, probe=dev.probe, others=unparked
    )
    assert not r.recovered and "not parked" in r.tried[0][1] and order == []


async def test_pwi_is_started_again_when_the_cycle_fails():
    order: list[str] = []

    class BrokenPDU(FakePDU):
        async def off(self, switch: int) -> None:  # off_time: the cycle, as one
            await self.cycle(switch)

        async def on(self, switch: int) -> None:
            pass

        async def cycle(self, switch, action="PowerCycle"):
            raise RuntimeError("PDU does not answer")

    async def hook(h, timeout):
        order.append(h["command"][0])
        return "ok"

    async def read(device, member):
        return {"AtPark": True, "CameraState": 0}[member]

    alarms: list[str] = []
    dev = Device()
    r = await ladder(PWI_CYCLE, pdu=BrokenPDU(), hook=hook, alarms=alarms).recover(
        "camera", reconnect=dev.reconnect, probe=dev.probe, others=read
    )
    assert not r.recovered and "PDU does not answer" in r.tried[0][1]
    assert order == ["stop-pwi", "start-pwi"]
    assert any("mount was not reinitialized" in a for a in alarms)


def test_requires_pwi_stop_validation():
    pc = PWI_CYCLE["powercycle"]
    with pytest.raises(ValueError, match="pwi_start hook"):
        DevicePolicy.from_dict({**PWI_CYCLE, "powercycle": {**pc, "pwi_start": None}})
    with pytest.raises(ValueError, match="requires_parked"):
        DevicePolicy.from_dict({**PWI_CYCLE, "requires_parked": False})
    # The telescope's own (panel) cycle stops and starts PWI too (legacy).
    RecoveryLadder.from_config(
        "t1", {"telescope": PWI_CYCLE, "camera": PWI_CYCLE, "guider": PWI_CYCLE}
    )


# -- the guider ------------------------------------------------------------------------------

GUIDER_POLICY = {"steps": ["reconnect", "restart"], "restart": OK_HOOK, "verify_timeout": 0.5}


def test_guider_errors_are_the_guiders():
    lad = RecoveryLadder.from_config("t2", {"guider": {"steps": ["reconnect"]}})
    names = {"telescope": "t2.telescope", "camera": "t2.camera"}
    for error in (
        "GuiderError('guider t2: not guiding after 10.0 s (acquiring: )')",
        "guider t2: failed: star lost 4 times",
    ):
        assert lad.device_for(error, names) == "guider"
    assert lad.device_for("DeviceError('t2.camera.StartExposure: x')", names) is None
    assert RecoveryLadder("t2", {}).device_for("GuiderError('guider t2: x')", names) is None


async def test_guider_ladder_on_the_guider_service(tmp_path):
    """The guider's rungs against the real service on its simulator:
    ``reconnect`` closes and opens the guide camera (POST /reconnect);
    a camera that will not open fails it, and the restart hook (the
    camera's driver restarted) mends it."""
    from robofast.guider.base import GuiderError
    from robofast.guider.service import GuiderRemote, GuiderService
    from tests.core.test_guider_loop import _service_config

    svc = await GuiderService(_service_config(tmp_path, calibrations={})).start()
    remote = GuiderRemote(svc.url, scope="t2", acquire_timeout=10)
    cam = svc.tap._camera
    opens = {"n": 0, "dead": False}
    real_open = cam.open

    async def open_():
        opens["n"] += 1
        if opens["dead"]:
            raise GuiderError("camera not found on USB")
        await real_open()

    cam.open = open_
    try:
        svc.guider._set_state("failed", "acquisition failed: no star")
        lad = RecoveryLadder.from_config(
            "t2",
            {"guider": GUIDER_POLICY},
            sleep=no_sleep,
        )

        async def probe(member):
            return await getattr(remote, member)()

        r = await lad.recover("guider", reconnect=remote.reconnect, probe=probe)
        assert r.recovered and r.tried == [("reconnect", "ok")] and opens["n"] == 1
        st = await remote.status()
        assert st["state"] == "idle" and st["reason"] == "camera reconnected"

        # The camera does not reopen: reconnect fails; the restart hook mends it.
        opens["dead"] = True

        async def hook(h, timeout):
            opens["dead"] = False
            return "camera driver restarted"

        lad = RecoveryLadder.from_config(
            "t2",
            {"guider": GUIDER_POLICY},
            sleep=no_sleep,
            hook=hook,
        )
        r = await lad.recover("guider", reconnect=remote.reconnect, probe=probe)
        assert [s for s, _ in r.tried] == ["reconnect", "restart"] and r.recovered
        assert "camera not found on USB" in r.tried[0][1]
        assert (await remote.status())["state"] == "idle"
    finally:
        await remote.stop("teardown")
        await svc.stop()


class RecoverableGuider:
    """A guider that cannot acquire until its camera is reconnected
    (``fails`` acquisitions in all; None: never acquires)."""

    def __init__(self, fails: int | None) -> None:
        self.fails = fails
        self.starts = 0
        self.reconnects = 0
        self.broken = False

    async def start(self, **params):
        self.starts += 1
        if self.broken or self.fails is None:
            from robofast.guider.base import GuiderError

            self.broken = True
            raise GuiderError("guider t1: not guiding after 10.0 s (acquiring: )")
        return {"state": "guiding"}

    async def check(self):
        return None

    async def stop(self, reason):
        return True

    async def reconnect(self):
        self.reconnects += 1
        if self.fails is not None:
            self.fails -= 1
            self.broken = self.fails > 0
        return {"state": "idle"}

    async def status(self):
        return {"state": "idle"}


async def test_sequencer_climbs_the_guiders_ladder_before_giving_up(make_rig):
    """night1108: T2's guider timed out three acquisitions in a row and the
    telescope gave up without trying anything. Now each guider failure
    climbs the guider's ladder first, like any device."""
    from robofast.plan import StaticPlan

    plan = StaticPlan([{"name": "x", "exptime": 0.05, "count": 2, "guide": True}], ["t1"])
    rig = make_rig(plan=plan, seq={"error_backoff": 0.1, "max_consecutive_errors": 3})
    unit = rig.sequencer.units["t1"]
    g = unit.guider = RecoverableGuider(fails=1)
    g.broken = True
    unit.recovery = RecoveryLadder.from_config(
        "t1", {"guider": {"steps": ["reconnect"], "verify_timeout": 0.05}}, sleep=no_sleep
    )
    await rig.start()
    await wait_until(lambda: any(h[2] == "complete" for h in plan.history), timeout=20)
    [done] = rig.timeline.events("recovery_done")
    assert done.detail["device"] == "guider" and done.detail["recovered"]
    assert g.reconnects == 1 and plan.history[-1][2] == "complete" and not unit.gave_up
    assert "t1 guider: recovered by reconnect" in unit.alarms


async def test_a_guider_that_never_recovers_sits_the_telescope_out(make_rig):
    from robofast.plan import StaticPlan

    plan = StaticPlan([{"name": "x", "exptime": 0.05, "count": 2, "guide": True}], ["t1"])
    rig = make_rig(plan=plan, seq={"error_backoff": 0.1, "max_consecutive_errors": 3})
    unit = rig.sequencer.units["t1"]
    g = unit.guider = RecoverableGuider(fails=None)

    async def failing_hook(h, timeout):
        raise RuntimeError("ASCOM Remote would not restart")

    unit.recovery = RecoveryLadder.from_config(
        "t1",
        {"guider": {"steps": ["reconnect", "restart"], "restart": OK_HOOK, "verify_timeout": 0.05}},
        sleep=no_sleep,
        hook=failing_hook,
    )
    await rig.start()
    await wait_until(lambda: unit.sitting_out is not None, timeout=30)
    [give] = rig.timeline.events("sitting_out")
    assert give.detail["reason"].startswith("recovery ladder exhausted (guider)")
    tried = [e.detail["tried"] for e in rig.timeline.events("recovery_done")]
    assert [t.split(":")[0] for r in tried for t in r] == ["reconnect", "restart"]
    assert g.reconnects >= 1
