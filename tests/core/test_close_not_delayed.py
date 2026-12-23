"""Two ways a wanted close was delayed: an unsafe verdict discarded with a
failed age read, and the unreadable-shutter re-close throttle after an open."""

from __future__ import annotations

import asyncio
import time

import pytest

from robofast.testing.checks import wait_until

pytestmark = pytest.mark.virtual_time

SHIPPED = dict(
    poll_interval=5.0,
    read_timeout=5.0,
    stale_after=60.0,
    reopen_hold=30.0,
    lease_ttl=1e6,
    shutter_timeout=120.0,
    dome_timeout=5.0,
)


@pytest.mark.parametrize("how", ["error", "hang"])
async def test_unsafe_verdict_survives_a_failed_age_read(make_rig, how):
    rig = make_rig(safety=SHIPPED, command_timeout=5.0)
    await rig.start(sequencer=False)
    lease = await asyncio.wait_for(rig.supervisor.request_open("t"), 200)
    await asyncio.wait_for(lease.wait_open(), 200)
    if how == "error":
        rig.oc.fail("age unreadable")
    else:
        rig.oc.hang()
    rig.weather.set_safe(False)
    t0 = time.monotonic()
    await asyncio.wait_for(lease.revoked.wait(), 200)
    assert time.monotonic() - t0 <= 11.0  # a poll and a read timeout, not stale_after
    assert "IsSafe=False" in lease.revoke_reason


@pytest.mark.parametrize("earlier_blip", [False, True])
@pytest.mark.parametrize("first_close_fails", [False, True])
async def test_shutter_unreadable_since_the_open_is_closed_without_throttle(
    make_rig, earlier_blip, first_close_fails
):
    rig = make_rig(
        safety={**SHIPPED, "heartbeat_interval": 10, "heartbeat_timeout": 60},
        heartbeat_timeout=60,
        command_timeout=5.0,
    )
    rig.dome._travel = 40.0
    await rig.start(sequencer=False)
    if earlier_blip:  # one throttled re-close of the shut roof
        await asyncio.sleep(12)
        rig.dome.status_override = "STATUS timeout"
        await asyncio.sleep(6)
        rig.dome.status_override = None
    await asyncio.wait_for(rig.supervisor.request_open("t"), 200)
    await wait_until(lambda: rig.timeline.first_event("open_commanded") is not None, 60)
    rig.dome.status_override = "STATUS timeout"  # not read once since the open
    await asyncio.sleep(60)
    assert rig.dome_open()

    close, fail = rig.dome.CloseShutter, [first_close_fails]

    def flaky_close():
        if fail[0]:
            fail[0] = False
            raise RuntimeError("PAC timeout")
        close()

    rig.dome.CloseShutter = flaky_close
    rig.weather.set_safe(False)
    t0 = time.monotonic()
    await wait_until(rig.dome_closed, 900)
    assert time.monotonic() - t0 <= 60.0  # travel plus a few polls, not 300 s
