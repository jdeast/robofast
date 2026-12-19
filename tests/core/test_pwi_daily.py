"""The daily PWI restart (robofast/pwi_daily.py): by day, parked, shutter
closed; through the telescope ladder's restart and home rungs; parked again
with PWI's clock checked. Fast tier: a PWI2 simulator and the PWI server in
this process (the fixtures of test_pwi_recovery.py)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from robofast import pwi_daily
from robofast.devices.pwi_sim import SIM_LATITUDE, SIM_LONGITUDE
from robofast.sky import Site
from robofast.when import sun_altitudes
from tests.core.test_pwi_recovery import no_sleep, pwi2, restart_hook, telescope  # noqa: F401

SITE = {"latitude": SIM_LATITUDE, "longitude": SIM_LONGITUDE, "elevation": 2000.0}


def _when(up: bool) -> datetime:
    """A time the Sun is well up (or well down) at the simulator's site."""
    noon = datetime(2026, 12, 19, 12, tzinfo=UTC) - timedelta(hours=SIM_LONGITUDE / 15.0)
    t = noon if up else noon + timedelta(hours=12)
    alt = float(sun_altitudes(Site(SIM_LATITUDE, SIM_LONGITUDE, 2000.0), [t])[0])
    assert (alt > 10) if up else (alt < -10)
    return t


def config(server, sim, **tel) -> dict:
    return {
        "site": SITE,
        "telescopes": {
            "t1": {
                "telescope": f"{server.address}/0",
                "recovery": {
                    "telescope": {
                        "steps": ["reconnect", "restart", "home", "powercycle"],
                        "restart": restart_hook(sim),
                        "verify_timeout": 1.0,
                        "step_timeout": 20.0,
                        "home_timeout": 20.0,
                        "powercycle": {"pdu": "127.0.0.1:9", "switch": 1},
                    }
                },
                **tel,
            },
            # No restart hook: not touched.
            "t9": {
                "telescope": "127.0.0.1:9/0",
                "recovery": {"telescope": {"steps": ["reconnect"]}},
            },
        },
    }


async def _parked(server) -> None:
    owner, grant = telescope(server)
    await grant.call("Park")
    for _ in range(500):
        if await grant.get("AtPark") is True:
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("never parked")
    owner.close()


async def _away(server) -> None:
    """Slew the mount off its park position and leave park_state unknown."""
    await _parked(server)
    owner, grant = telescope(server)
    await grant.call("Unpark")
    await grant.call("SlewToAltAzAsync", 120.0, 45.0)
    for _ in range(1000):
        rep = json.loads(await grant.call("Action", "Status", ""))
        if not rep["at_park_position"] and not await grant.get("Slewing"):
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("never left the park position")
    owner.close()
    server.mount.park_state = "unknown"


async def test_restart_rehomes_parks_and_checks_the_clock(pwi2):  # noqa: F811 (test_pwi_recovery fixture)
    sim, server = pwi2()
    await _parked(server)
    events: list = []
    status, reports = await pwi_daily.run(
        config(server, sim),
        now=_when(up=True),
        event=lambda what, **kw: events.append((what, kw)),
        sleep=no_sleep,
    )
    assert status == 0, reports
    (r,) = reports
    assert r["telescope"] == "t1" and r["ok"] and r["parked"] and r["homed"]
    assert r["tried"][0].startswith("restart")
    assert abs(r["clock_offset_s"]) < pwi_daily.CLOCK_TOLERANCE
    m = sim.model
    assert m.connected and all(m.enabled) and m.homed
    cmds = [c.split("&")[0] for c in m.commands]
    # The restart happened (the simulator came back disconnected), then the home.
    assert cmds.index("mount:connect") < cmds.index("mount:findhome")
    assert ("pwi_daily_done", r) in events


async def test_a_telescope_that_is_not_parked_is_not_touched(pwi2):  # noqa: F811 (test_pwi_recovery fixture)
    sim, server = pwi2()
    await _away(server)
    before = len(sim.model.commands)
    status, reports = await pwi_daily.run(config(server, sim), now=_when(up=True), sleep=no_sleep)
    assert status == 2
    assert reports == [{"telescope": "t1", "refused": "t1 is not parked"}]
    assert not any("connect" in c or "findhome" in c for c in sim.model.commands[before:])


async def test_refused_at_night(pwi2):  # noqa: F811 (test_pwi_recovery fixture)
    sim, server = pwi2()
    await _parked(server)
    before = len(sim.model.commands)
    status, reports = await pwi_daily.run(config(server, sim), now=_when(up=False), sleep=no_sleep)
    assert status == 2 and "the Sun is at" in reports[0]["refused"]
    assert sim.model.commands[before:] == [] or all(
        c.startswith(("system", "mount:status")) for c in sim.model.commands[before:]
    )


class _Dome:
    def __init__(self, status: int) -> None:
        self.status = status

    async def get(self, member: str, *, timeout: float) -> int:
        assert member == "ShutterStatus"
        return self.status


@pytest.mark.parametrize("shutter, refused", [(0, True), (2, True), (4, True), (1, False)])
async def test_the_shutter_must_be_closed(shutter, refused):
    cfg = {"site": SITE}
    if refused:
        with pytest.raises(pwi_daily.Refused, match="shutter is not closed"):
            await pwi_daily.sun_and_shutter(cfg, 0.0, _when(up=True), _Dome(shutter))
    else:
        await pwi_daily.sun_and_shutter(cfg, 0.0, _when(up=True), _Dome(shutter))


def test_only_telescopes_with_a_restart_hook():
    cfg = {
        "telescopes": {
            "t1": {"recovery": {"telescope": {"restart": {"command": ["true"]}}}},
            "t2": {"recovery": {"telescope": {"steps": ["reconnect"]}}},
            "t3": {},
        }
    }
    assert list(pwi_daily.restartable(cfg)) == ["t1"]
    pol = pwi_daily.daily_policy(cfg["telescopes"]["t1"])
    assert list(pol.steps) == ["restart", "home"]


async def test_check_only_touches_nothing(pwi2):  # noqa: F811 (test_pwi_recovery fixture)
    sim, server = pwi2()
    await _parked(server)
    before = len(sim.model.commands)
    status, reports = await pwi_daily.run(
        config(server, sim), now=_when(up=True), check_only=True, sleep=no_sleep
    )
    assert status == 0 and reports == [{"telescope": "t1", "checked": True}]
    assert not any("connect" in c or "findhome" in c for c in sim.model.commands[before:])


async def test_regression_20261219_a_restarted_pwi_server_still_at_park_is_restarted(pwi2):  # noqa: F811 (test_pwi_recovery fixture)
    """The 20:00 UTC deploy restarts the PWI servers: a server that has not
    parked the mount itself reads park_state "unknown" (AtPark false) for a
    mount still standing at its park position, and the daily restart
    refused all three telescopes on 2026-12-19."""
    sim, server = pwi2()
    await _parked(server)
    server.mount.park_state = "unknown"  # as a freshly restarted server
    status, reports = await pwi_daily.run(config(server, sim), now=_when(up=True), sleep=no_sleep)
    assert status == 0, reports
    assert reports[0]["parked"] is True


async def test_unknown_park_state_away_from_the_park_position_is_refused(pwi2):  # noqa: F811 (test_pwi_recovery fixture)
    sim, server = pwi2()
    await _away(server)
    status, reports = await pwi_daily.run(config(server, sim), now=_when(up=True), sleep=no_sleep)
    assert status == 2 and reports[0]["refused"] == "t1 is not parked"
