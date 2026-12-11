"""The PWI server's RotatorFindHome Action (PWI2 ``rotatorN findhome``):
off unless configured, only while parked, derotation off first, waits for
the end of the search, bounded (docs/guider.md, "Rotation")."""

from __future__ import annotations

import json

import pytest

from tests.core.test_pwi import T, device, make, until  # noqa: F401  (fixture)


async def _parked(server):
    tel = await device(server)
    await tel.call("Park", timeout=T)
    await until(lambda: tel.get("AtPark", timeout=T), what="parked")
    return tel


async def test_rotator_home_is_off_unless_configured(make):  # noqa: F811
    sim, server = make("pwi2")
    tel = await _parked(server)
    with pytest.raises(Exception, match="allow_rotator_home"):
        await tel.call("Action", "RotatorFindHome", "fau", timeout=T)
    assert not [c for c in sim.model.commands if "findhome" in c and "rotator" in c]
    await tel.aclose()


async def test_rotator_home_only_while_parked(make):  # noqa: F811
    sim, server = make("pwi2", allow_rotator_home=True)
    tel = await device(server)
    with pytest.raises(Exception, match="park the telescope first"):
        await tel.call("Action", "RotatorFindHome", "fau", timeout=T)
    assert not [c for c in sim.model.commands if c.startswith("rotator")]
    await tel.aclose()


async def test_rotator_home_stops_derotation_homes_and_waits(make):  # noqa: F811
    sim, server = make("pwi2", allow_rotator_home=True)
    tel = await _parked(server)
    sim.model.rotators[2].pos = sim.model.rotators[2].target = 40.0
    out = json.loads(await tel.call("Action", "RotatorFindHome", "fau", timeout=30))
    assert out["port"] == 2
    cmds = [c for c in sim.model.commands if c.startswith("rotator")]
    assert cmds == ["rotator2:derotatestop", "rotator2:findhome"]
    r = sim.model.rotators[2]
    assert r.pos == r.HOME and not r.finding_home and not r.derotating
    assert sim.model.rotators[1].homes == 0
    await tel.aclose()


async def test_a_rotator_home_that_never_ends_is_stopped_and_fails(make):  # noqa: F811
    sim, server = make("pwi2", allow_rotator_home=True, rotator_home_timeout=3.0)
    tel = await _parked(server)
    sim.model.rotators[2].home_fails = True
    with pytest.raises(Exception, match="still homing"):
        await tel.call("Action", "RotatorFindHome", "fau", timeout=30)
    assert "rotator2:stop" in sim.model.commands
    await tel.aclose()


async def test_rotator_home_is_pwi2_only(make):  # noqa: F811
    _sim, server = make("pwi4", allow_rotator_home=True)
    tel = await _parked(server)
    with pytest.raises(Exception, match="not on pwi4"):
        await tel.call("Action", "RotatorFindHome", "fau", timeout=T)
    await tel.aclose()
