"""A telescope's mount ladder outside a generation (robofast/sequencer.py,
"The closed phase") and after an operator's manual control ends
(docs/console.md, "Manual control").

n20261215 (Aqawan 2, T4): PWI2 lost the mount during an operator's manual
session; the operator released T4 "so the recovery ladder handles it", but
no rung ever ran: the release went straight to the next observation, and
once the generation ended the park while waiting for a lease failed and no
lease could be granted with T4 unparked. The whole night at the shipped
timings is in tests/core/test_fault_nights.py
(``test_regression_20261215_a_disconnected_unparked_mount_gets_its_ladder``).
"""

from __future__ import annotations

import asyncio
import time

import pytest

from robofast.console.hold import OperatorHold, read_holds, send_command
from robofast.plan import CallablePlan, Observation
from robofast.recovery import RecoveryLadder
from robofast.testing.checks import wait_until
from robofast.testing.fakes import FakeDeviceError, FakePWI, FakeTelescope


def test_fake_pwi_server_refuses_a_park_while_pwi_is_not_connected():
    tel = FakeTelescope()
    tel.pwi = FakePWI()
    tel.Unpark()
    tel.pwi.model.disconnect()
    with pytest.raises(FakeDeviceError, match="PWI is not connected to the mount"):
        tel.Park()
    assert not tel.AtPark
    tel.Action("MountConnect")
    tel.Park()
    assert tel._parked


async def test_mount_fault_reads_the_pwi_servers_status():
    tel = FakeTelescope()
    ladder = RecoveryLadder.from_config("t1", {"telescope": {"steps": ["reconnect"]}})

    async def probe(member):
        return getattr(tel, member)

    async def call(member, *args):
        return getattr(tel, member)(*args)

    assert await ladder.mount_fault(probe, call) is None  # not a PWI server
    tel.pwi = FakePWI()
    assert await ladder.mount_fault(probe, call) is None
    tel.pwi.model.disconnect()
    assert await ladder.mount_fault(probe, call) == "PWI is not connected to the mount"


@pytest.mark.virtual_time
async def test_regression_20261215_release_hands_a_faulted_mount_to_the_ladder(make_rig, tmp_path):
    """The operator releases a telescope whose PWI lost the mount during the
    session: its telescope ladder runs at once (here its reconnect rung:
    MountConnect, MotorsEnable), and it observes robotically again."""
    k = iter(range(10**6))
    inner = CallablePlan(lambda: Observation(f"target{next(k)}", exptime=5.0, count=1))
    hold = OperatorHold(inner, ["t1"], tmp_path / "control", poll=0.5)
    rig = make_rig(telescopes=1, plan=hold, seq={"idle_release_after": None})
    tel, cam = rig.tels[0], rig.cams[0]
    tel.pwi = FakePWI()
    unit = rig.sequencer.units["t1"]
    unit.recovery = RecoveryLadder.from_config(
        "t1",
        {
            "telescope": {
                "steps": ["reconnect"],
                "connect_settle": 1.0,
                "enable_settle": 1.0,
            }
        },
    )
    await rig.start()
    serve = asyncio.create_task(hold.serve())
    tl = rig.timeline
    try:
        await wait_until(lambda: cam.exposures_started > 0, 60, every=0.5, what="observing")
        send_command(tmp_path / "control", "manual", ["t1"], operator="al", reason="look")
        await wait_until(
            lambda: (read_holds(tmp_path / "control") or {}).get("manual", {}).get("t1", {})
            .get("active"),
            60,
            every=0.5,
            what="manual session running",
        )  # fmt: skip
        tel.pwi.model.disconnect()  # PWI2 lost the mount mid-session
        send_command(tmp_path / "control", "release", ["t1"], operator="al", reason="ladder")
        await wait_until(lambda: tl.events("manual_end"), 30, every=0.5, what="released")
        n = cam.exposures_started
        await wait_until(lambda: cam.exposures_started > n, 900, every=1.0, what="t1 robotic again")
    finally:
        serve.cancel()
        await rig.stop()
    errors = [e.detail["error"] for e in tl.events("telescope_error")]
    assert any("Status after manual control" in e for e in errors), errors
    steps = [(e.detail["step"], e.detail["ok"]) for e in tl.events("recovery_step")]
    assert ("reconnect", True) in steps
    assert tel.pwi.model.connected and not unit.gave_up


@pytest.mark.virtual_time
async def test_an_unrecoverable_unparked_mount_is_escalated_once(make_rig):
    """While waiting for a lease, a mount the ladder cannot bring back (its
    controller does not answer PWI) exhausts the ladder: escalated (no agent
    here: a person is told) and the telescope gives up for the night, once;
    the sequencer does not loop on it, and the night ends."""
    rig = make_rig(
        telescopes=1,
        safety={"park_before_close": True, "reopen_hold": 600.0},
        seq={"lease_wait_recheck": 30.0},
    )
    tel = rig.tels[0]
    tel.pwi = FakePWI()
    unit = rig.sequencer.units["t1"]
    unit.recovery = RecoveryLadder.from_config(
        "t1",
        {
            "telescope": {
                "steps": ["reconnect"],
                "connect_settle": 1.0,
                "mount_connect_timeout": 5.0,
            }
        },
    )
    tl = rig.timeline
    await rig.start()
    try:
        await wait_until(
            lambda: tl.events("startup_cleanup_done"), 60, every=0.5, what="startup cleanup"
        )
        tel.Unpark()
        m = tel.pwi.model
        with m.lock:
            m.disconnect()
            m.controller_down = True
        await wait_until(lambda: unit.sitting_out, 1800, every=1.0, what="sits out")
        t = time.monotonic()
        await asyncio.sleep(600.0)
    finally:
        await rig.stop()
    assert len(tl.events("recovery_start")) == 1
    [gave] = tl.events("sitting_out")
    assert "not parked while waiting for a lease" in gave.detail["reason"]
    assert not [e for e in tl.events("recovery_start") if e.t > t]
    assert not tl.events("lease_granted")
