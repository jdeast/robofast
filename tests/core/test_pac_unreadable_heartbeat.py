"""A slow PAC with a hardware heartbeat (onsky1210, 2026-12-11 02:16 UTC).

Aqawan 1's PAC answered slowly all night (no complete reply within 4 s,
~130 times an hour; the LAN pinged clean). 16 s into an open the supervisor
could not read the shutter, closed the roof on a clear night and held it shut
for 30 minutes. Legacy ``domeControl.py`` never closed for a failed read: it
pinged the PAC every 14 s and let the PAC's own 60 s heartbeat timeout close
the roof if the pings stopped. Now, with a hardware heartbeat, an unreadable
shutter or fault channel alone raises an alarm (and blocks new leases) but does
not close; without one, the 15 s grace still closes; a shutter that *reports*
an error still closes at once.
"""

from __future__ import annotations

import asyncio
import json

from robofast.safety import SafetyConfig
from robofast.testing.checks import wait_until

# stale_after 5 s (the rig's 0.6 s is tuned for short tests): this test sleeps
# 16.5 s of real time, and on a loaded CI runner a weather poll can slip past
# 0.6 s and revoke the lease for a reason the test is not about (2026-12-11).
HB = dict(attended_only=None, heartbeat_interval=0.1, heartbeat_timeout=2.0, stale_after=5.0)


def _rig(make_rig, **safety):
    rig = make_rig(safety={**HB, **safety}, heartbeat_timeout=2.0)
    state = {"faults": "ok"}
    action = rig.dome.Action

    def faults(name: str, parameters: str = "") -> str:
        if name != "Faults":
            return action(name, parameters)
        if state["faults"] == "down":
            raise RuntimeError("PAC STATUS: no complete reply within 4.0 s")
        return json.dumps({"fault": False, "error": False})

    rig.dome.Action = faults
    return rig, state


async def _open(rig):
    lease = await asyncio.wait_for(rig.supervisor.request_open("seq"), 5)

    async def renew() -> None:
        while True:
            lease.renew()
            await asyncio.sleep(0.1)

    renewer = asyncio.create_task(renew())
    await asyncio.wait_for(lease.wait_open(), 5)
    return lease, renewer


def test_the_grace_follows_the_heartbeat() -> None:
    assert SafetyConfig().unreadable_grace(None) == 15.0
    hb = SafetyConfig(heartbeat_interval=10, heartbeat_timeout=60)
    assert hb.unreadable_grace(None) is None
    assert hb.unreadable_grace(5.0) == 5.0  # an explicit value is kept


async def test_regression_20261211_slow_pac_does_not_close_a_heartbeat_enclosure(make_rig):
    rig, state = _rig(make_rig, fault_action="Faults")
    await rig.start(sequencer=False)
    lease, renewer = await _open(rig)
    try:
        rig.dome.status_override = "PAC: no answer within 4.5 s"
        state["faults"] = "down"
        await asyncio.sleep(16.5)  # past the old 15 s grace (real time: the supervisor's clock)
        assert lease.live and rig.dome_open()
        assert not rig.timeline.events("lease_revoked")
        assert not rig.timeline.events("close_commanded")
        assert rig.supervisor.status()["shutter_hold_for"] in (None, 0, 0.0)
        alarms = [e for e in rig.timeline.events("alarm") if "heartbeat is the backstop" in str(e)]
        assert alarms, "the unreadable PAC is alarmed"
        # The PAC answers again: nothing to undo.
        rig.dome.status_override = None
        state["faults"] = "ok"
        await asyncio.sleep(0.5)
        assert lease.live and rig.dome_open() and rig.supervisor.fault is None
    finally:
        renewer.cancel()
        lease.release()


async def test_a_shutter_error_still_closes_at_once_with_a_heartbeat(make_rig):
    rig, _ = _rig(make_rig)
    await rig.start(sequencer=False)
    lease, renewer = await _open(rig)
    try:
        rig.dome.status_override = 4  # shutterError: a reading, not a missing one
        await asyncio.wait_for(lease.revoked.wait(), 2)
        assert "shutter in error" in lease.revoke_reason
        await wait_until(lambda: rig.timeline.first_event("close_commanded"), 2, what="close")
    finally:
        renewer.cancel()
        rig.dome.status_override = None
        lease.release()


async def test_an_explicit_grace_still_closes_with_a_heartbeat(make_rig):
    rig, _ = _rig(make_rig, shutter_unreadable_grace=0.3)
    await rig.start(sequencer=False)
    lease, renewer = await _open(rig)
    try:
        rig.dome.status_override = "unreachable"
        await asyncio.wait_for(lease.revoked.wait(), 2)
        assert "unreadable" in lease.revoke_reason
    finally:
        renewer.cancel()
        rig.dome.status_override = None
        lease.release()
