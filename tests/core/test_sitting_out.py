"""A telescope that sits out, and is let back in (robofast/sequencer.py,
"Sitting out"; docs/recovery.md, "When recovery fails"; JDE 2026-12-18): no
ladder, escalation or error count drops a telescope for the night. The
whole-night regressions are in tests/core/test_fault_nights.py
(``test_regression_20261218_*``)."""

from __future__ import annotations

import asyncio
import json

from robofast.console.hold import OperatorHold, send_command
from robofast.owner import DeviceOwner
from robofast.plan import StaticPlan
from robofast.recovery import RecoveryLadder
from robofast.sequencer_service import snapshot
from robofast.testing.checks import wait_until
from robofast.testing.fakes import FakeCamera, FakeDeviceError

from .test_escalation import agent


async def no_sleep(s: float) -> None:
    await asyncio.sleep(0)


class BreakableCamera(FakeCamera):
    broken = False

    async def _gate(self) -> None:
        await super()._gate()
        if self.broken:
            raise FakeDeviceError("camera driver crashed")


def camera_rig(make_rig, escalate=None, **seq):
    """Two telescopes; t1's camera breaks on demand, its ladder (one
    reconnect) cannot fix it."""
    rig = make_rig(exptime=0.05, count=10_000, telescopes=2, seq={"error_backoff": 0.1, **seq})
    cam = BreakableCamera()
    unit = rig.sequencer.units["t1"]
    unit.camera = DeviceOwner("t1.camera", lambda: cam, rig.timeline, default_timeout=0.5)
    entry: dict = {"camera": {"steps": ["reconnect"], "verify_timeout": 0.1}}
    if escalate is not None:
        entry["escalate"] = escalate
    unit.recovery = RecoveryLadder.from_config("t1", entry, sleep=no_sleep)
    return rig, cam, unit


async def test_an_exhausted_ladder_sits_out_and_rejoins_at_the_next_observation(make_rig):
    """Exhausted (no agent): the telescope sits out, the other observes on;
    at its next check (an observation boundary of the other's, or
    ``sit_out_recheck``) it passes once the camera works again, and it
    rejoins without anybody's help."""
    rig, cam, unit = camera_rig(make_rig, sit_out_min_gap=0.5, sit_out_recheck=1.0)
    await rig.start()
    await wait_until(lambda: cam.exposures_started >= 1, timeout=10)
    cam.broken = True
    await wait_until(lambda: unit.sitting_out is not None, timeout=20)
    assert not unit.readmit_required and not unit.gave_up
    snap = snapshot(rig.sequencer)["telescopes"]["t1"]
    assert snap["state"] == "sitting_out" and "recovery ladder exhausted" in snap["sitting_out"]
    # Still broken: its checks fail, and it stays out.
    await wait_until(
        lambda: [e for e in rig.timeline.events("sit_out_check") if not e.detail["ok"]],
        timeout=20,
    )
    assert unit.sitting_out is not None
    cam.broken = False
    n = cam.exposures_started
    await wait_until(lambda: cam.exposures_started > n, timeout=20)
    assert unit.sitting_out is None
    [back] = rig.timeline.events("rejoined")
    # Its check (the ladder's verify), or its ladder again when the verify
    # ran while it was still broken.
    how = back.detail["how"]
    assert "passed robofast's check" in how or "recovered by reconnect" in how
    assert len(rig.timeline.events("incident")) == 1  # the checks open none


async def test_the_same_error_three_times_waits_for_a_readmit(make_rig, tmp_path):
    """The same error again and again, each one "recovered" by the ladder
    (reconnect, its only rung) but never proven by a science step (JDE
    2026-12-26): the second is escalated (no agent: a person), out until let
    back in -- no automatic check, even with the device answering. The
    console's readmit (through the command box) lets it back in."""
    rig, cam, unit = camera_rig(make_rig, max_consecutive_errors=3, sit_out_min_gap=0.1)
    seq = rig.sequencer
    # Every exposure fails at the readout, the device answering fine.
    fails = {"on": False}
    orig = cam.StartExposure

    def start(*a, **kw):
        if fails["on"]:
            raise FakeDeviceError("readout lost")
        return orig(*a, **kw)

    cam.StartExposure = start
    await rig.start()
    await wait_until(lambda: cam.exposures_started >= 1, timeout=10)
    fails["on"] = True
    await wait_until(lambda: unit.readmit_required, timeout=30)
    [out] = rig.timeline.events("sitting_out")
    assert out.detail["readmit_required"] and "before proving itself" in out.detail["reason"]
    assert len(rig.timeline.events("recovery_start")) == 2
    [inc] = rig.timeline.events("incident")
    assert inc.detail["outcome"] == "dropped" and "until let back in" in inc.detail["summary"]
    fails["on"] = False
    await asyncio.sleep(3.0)  # the other telescope's observations: no check
    assert unit.sitting_out is not None and not rig.timeline.events("sit_out_check")
    # The operator lets it back in.
    hold = OperatorHold(seq.plan, ["t1", "t2"], tmp_path / "ctl")
    hold.set_operator_hooks(readmit=seq.readmit)
    send_command(tmp_path / "ctl", "readmit", ["t1"], operator="jde", reason="driver restarted")
    [res] = hold.take_in()
    assert res["ok"] and res["was_out"] == {"t1": True}
    n = cam.exposures_started
    await wait_until(lambda: cam.exposures_started > n, timeout=20)
    assert unit.sitting_out is None and not unit.readmit_required
    assert rig.timeline.events("readmit")[0].detail["operator"] == "jde"


async def test_regression_20261226_the_same_error_climbs_on_instead_of_escalating(make_rig):
    """JDE 2026-12-26 (T4 n20261224/25): the same error counted to the limit
    escalated while the ladder still had a rung that would fix it. A rung
    that worked is provisional until a science step proves it; a repeat
    before then climbs on, and the count does not cut the ladder short.
    Here the limit is 2 and the ladder reconnect, restart: reconnect "works"
    and changes nothing, the same error comes back, and the restart (the
    cure) runs: no escalation, and the next exposure proves it."""
    rig, cam, unit = camera_rig(make_rig, max_consecutive_errors=2)
    fails = {"on": False}
    orig = cam.StartExposure

    def start(*a, **kw):
        if fails["on"]:
            raise FakeDeviceError("readout lost")
        return orig(*a, **kw)

    cam.StartExposure = start

    async def hook(h, timeout):
        fails["on"] = False  # the vendor software restarted: it works again
        return "ok"

    unit.recovery = RecoveryLadder.from_config(
        "t1",
        {"camera": {"steps": ["reconnect", "restart"], "restart": {"command": ["x"]},
                    "verify_timeout": 0.1}},
        sleep=no_sleep,
        hook=hook,
    )  # fmt: skip
    await rig.start()
    await wait_until(lambda: cam.exposures_started >= 1, timeout=10)
    fails["on"] = True
    tl = rig.timeline
    await wait_until(lambda: tl.events("recovery_proven") or tl.events("sitting_out"), timeout=30)
    steps = [(e.detail["step"], e.detail["ok"]) for e in tl.events("recovery_step")]
    assert steps == [("reconnect", True), ("restart", True)], steps
    errors = [e.detail["error"] for e in tl.events("telescope_error")]
    assert len(errors) == 2 and errors[0] == errors[1], errors
    assert not tl.events("escalation_start") and not tl.events("sitting_out")
    assert unit.sitting_out is None and not unit.readmit_required
    [proven] = tl.events("recovery_proven")
    assert proven.detail["device"] == "camera"


async def test_after_three_the_agents_retry_lets_it_back_in(make_rig, tmp_path):
    """The agent asks for a retry and robofast's own check passes: back in,
    with no operator."""
    cmd = agent(tmp_path, "print('the camera is fine now')\n")
    rig, cam, unit = camera_rig(
        make_rig, escalate={"agent": {"command": cmd, "timeout": 30}}, max_consecutive_errors=3
    )
    fails = {"on": False}
    orig = cam.StartExposure

    def start(*a, **kw):
        if fails["on"]:
            raise FakeDeviceError("readout lost")
        return orig(*a, **kw)

    cam.StartExposure = start
    await rig.start()
    await wait_until(lambda: cam.exposures_started >= 1, timeout=10)
    fails["on"] = True
    await wait_until(lambda: rig.timeline.events("escalation_start"), timeout=30)
    fails["on"] = False
    [inc] = await _incidents(rig)
    assert inc.detail["outcome"] == "recovered"
    n = cam.exposures_started
    await wait_until(lambda: cam.exposures_started > n, timeout=20)
    assert unit.sitting_out is None and not unit.readmit_required


async def _incidents(rig):
    await wait_until(lambda: rig.timeline.events("incident"), timeout=30)
    return rig.timeline.events("incident")


def test_the_console_readmit_is_a_flag_action_with_a_reason(tmp_path):
    plan = OperatorHold(StaticPlan([], ["t1"]), ["t1"], tmp_path)
    calls = []
    plan.set_operator_hooks(readmit=lambda t, who, why: calls.append((t, who, why)) or True)
    send_command(tmp_path, "readmit", ["t1"], operator="bob", reason="fixed the cable")
    [res] = plan.take_in()
    assert res["ok"] and calls == [("t1", "bob", "fixed the cable")]
    assert plan.held == set()  # it holds and stops nothing


def test_the_night_state_keeps_who_sits_out(tmp_path):
    from datetime import UTC, datetime

    from robofast.night_state import NightState

    when = datetime(2026, 12, 18, 7, 0, tzinfo=UTC)
    ns = NightState(tmp_path / "ns.json", lambda t: "n20261217", lambda: when).load()
    t = ns.telescope("t4")
    t.sitting_out, t.sit_out_device, t.readmit_required = "ladder exhausted", "telescope", True
    ns.save()
    saved = json.loads((tmp_path / "ns.json").read_text())["telescopes"]["t4"]
    assert saved["sitting_out"] == "ladder exhausted" and saved["readmit_required"] is True
    again = NightState(tmp_path / "ns.json", lambda t: "n20261217", lambda: when).load()
    t4 = again.telescopes["t4"]
    assert (t4.sitting_out, t4.sit_out_device, t4.readmit_required) == (
        "ladder exhausted",
        "telescope",
        True,
    )


async def test_regression_20261230_a_dead_pc_on_one_telescope_does_not_close_the_other(make_rig):
    """n20261230 (JDE 2026-12-31 "T2 shouldn't depend on t1"): T1's camera
    hung, the ladder and the escalation agent's PC reboot failed, and
    telcom1 never came back: T1's camera *and* mount unreadable. T1 sat out
    (rightly), but the supervisor refused every lease because it could not
    confirm T1 parked: Aqawan 1 stayed closed all night and T2 never
    observed (265 ``lease_waiting``).

    Here: two telescopes, the supervisor checking park before every lease.
    T1's camera breaks and its PC dies (the mount fails too); T1 sits out.
    The weather closes the roof and clears: the sequencer excuses T1 when
    it asks for the lease, the roof reopens, and T2 observes again."""
    rig = make_rig(
        exptime=0.05,
        count=10_000,
        telescopes=2,
        supervise_parking=True,
        safety=dict(reopen_hold=0.1),
        seq={"error_backoff": 0.1, "sit_out_min_gap": 0.5, "sit_out_recheck": 1.0},
    )
    cam = BreakableCamera()
    unit = rig.sequencer.units["t1"]
    unit.camera = DeviceOwner("t1.camera", lambda: cam, rig.timeline, default_timeout=0.5)
    unit.recovery = RecoveryLadder.from_config(
        "t1", {"camera": {"steps": ["reconnect"], "verify_timeout": 0.1}}, sleep=no_sleep
    )
    t2cam = rig.cams[1]
    await rig.start()
    await wait_until(lambda: cam.exposures_started >= 1, timeout=10)
    cam.broken = True
    rig.tels[0].fail("telcom1 down")  # the PC: the mount is unreadable too
    await wait_until(lambda: unit.sitting_out is not None, timeout=20)
    rig.weather.set_safe(False)
    await wait_until(lambda: rig.dome_closed(), timeout=20)
    n = t2cam.exposures_started
    rig.weather.set_safe(True)
    await wait_until(lambda: t2cam.exposures_started > n, timeout=20, what="T2 observing again")
    assert rig.dome_open()
    assert unit.sitting_out is not None
    waived = [
        e for e in rig.timeline.events("alarm") if "out of the night" in e.detail.get("msg", "")
    ]
    assert waived and "t1.telescope" in waived[-1].detail["msg"]
