"""The PWI server's RotatorDerotateStop Action (PWI2 ``rotatorN derotatestop``)
and per-port focuser limits (``focus_limits``).

RotatorDerotateStop: the sequencer sends it whenever it selects the FAU
port, because only the imaging port derotates (legacy cdk700.acquireTarget)
and PWI2 turns derotation back on when it restarts (T4, 2026-12-21: the FAU
rotator then drifted 0 -> 38 deg through the night and every acquisition at
a large angle failed). It moves nothing, so it needs no park."""

from __future__ import annotations

import json

import pytest

from robofast.devices.pwi_server import PWIConfig, _derotate_flag
from tests.core.test_pwi import T, config, device, make, until  # noqa: F401  (fixture)


async def test_derotate_stop_stops_and_verifies_without_parking(make):  # noqa: F811
    sim, server = make("pwi2")
    tel = await device(server)
    assert sim.model.rotators[2].derotating
    out = json.loads(await tel.call("Action", "RotatorDerotateStop", "fau", timeout=T))
    assert out == {"port": 2, "verified": True}
    assert not sim.model.rotators[2].derotating
    assert sim.model.rotators[1].derotating  # the imaging port keeps derotating
    cmds = [c for c in sim.model.commands if c.startswith("rotator")]
    assert cmds == ["rotator2:derotatestop"]
    await tel.aclose()


async def test_derotate_stop_defaults_to_the_m3_port(make):  # noqa: F811
    sim, server = make("pwi2")
    tel = await device(server)
    await tel.call("Action", "SelectPort", "fau", timeout=T)
    out = json.loads(await tel.call("Action", "RotatorDerotateStop", "", timeout=T))
    assert out["port"] == 2 and not sim.model.rotators[2].derotating
    await tel.aclose()


async def test_a_restart_turning_derotation_on_is_stopped_again(make):  # noqa: F811
    sim, server = make("pwi2")
    tel = await device(server)
    await tel.call("Action", "RotatorDerotateStop", "fau", timeout=T)
    sim.model.rotators[2].derotating = True  # PWI2 restarted
    await tel.call("Action", "RotatorDerotateStop", "fau", timeout=T)
    assert not sim.model.rotators[2].derotating
    await tel.aclose()


async def test_derotation_that_will_not_stop_fails_clearly(make):  # noqa: F811
    sim, server = make("pwi2", derotate_verify_timeout=1.0)
    tel = await device(server)
    sim.model.rotators[2].derotate_stuck = True
    with pytest.raises(Exception, match="still derotating"):
        await tel.call("Action", "RotatorDerotateStop", "fau", timeout=30)
    await tel.aclose()


async def test_derotate_stop_is_pwi2_only(make):  # noqa: F811
    _sim, server = make("pwi4")
    tel = await device(server)
    with pytest.raises(Exception, match="not on pwi4"):
        await tel.call("Action", "RotatorDerotateStop", "fau", timeout=T)
    await tel.aclose()


def test_derotate_flag_reads_the_ports_own_flag_or_a_matching_generic_one():
    # PWI2 as on the telescopes: the flag only under <rotator>.
    raw = {
        "rotator.position": "41.372",
        "rotator2.position": "41.372",
        "rotator.altaz_derotate": "False",
        "rotator1.position": "-3.993",
    }
    assert _derotate_flag(raw, 2) is False
    # <rotator> is the other port's rotator (T1 2026-12-21): unknown, not False.
    raw = {
        "rotator.position": "358.603",
        "rotator1.position": "358.603",
        "rotator2.position": "1.493",
        "rotator.altaz_derotate": "True",
    }
    assert _derotate_flag(raw, 2) is None
    assert _derotate_flag(raw, 1) is True
    assert _derotate_flag({"rotator2.altaz_derotate": "True"}, 2) is True
    assert _derotate_flag({}, 2) is None


# -- per-port focuser limits ------------------------------------------------------


def test_focus_limits_parse_and_validate():
    cfg = config(1, "pwi2", focus_limits={"1": [455, 33000], "2": [100, 33000]})
    assert cfg.focus_limits == {1: (455.0, 33000.0), 2: (100.0, 33000.0)}
    for bad in ({"3": [1, 2]}, {"1": [5, 5]}, {"1": [-1, 5]}, {"1": "x"}):
        with pytest.raises(ValueError, match="focus_limits"):
            config(1, "pwi2", focus_limits=bad)
    assert config(1, "pwi2").focus_limits == {}
    assert isinstance(cfg, PWIConfig)


async def test_focus_move_uses_the_ports_limits(make):  # noqa: F811
    _sim, server = make("pwi2", focus_limits={"1": [455, 33000], "2": [100, 33000]})
    tel = await device(server)
    foc = await device(server, "focuser")
    await tel.call("Action", "SelectPort", "fau", timeout=T)
    await foc.call("Move", 200, timeout=T)  # port 2 allows 100
    await tel.call("Action", "SelectPort", "imager", timeout=T)
    with pytest.raises(Exception, match=r"outside \[455.0, 33000.0\] \(port 1\)"):
        await foc.call("Move", 200, timeout=T)
    await foc.aclose()
    await tel.aclose()
