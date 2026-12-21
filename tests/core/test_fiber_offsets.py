"""The fiber offsets (JDE 2026-12-11): ``fiber_focus_offset`` (focuser steps
added to the FAU autofocus's best focus before a spectrum) and
``fiber_offset`` (FAU pixels added to the fiber pixel to make the guide
setpoint). Both default to zero, which changes nothing; both are recorded in
the guider's status, the spectrum sidecar and the KiwiSpec header."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import numpy as np
import pytest

from robofast.guider.base import GuiderError, VirtualClock
from robofast.guider.loop import GuideConfig
from tests.core.test_guider_loop import TARGET, _guide_for, _rig, _seeing

# -- the focus offset ---------------------------------------------------------------------


class _Focuser:
    """An Alpaca focuser that moves at once (``Move`` logged)."""

    def __init__(self, position: float = 20000.0, max_step: int = 30000) -> None:
        self.position, self.max_step, self.moves = position, max_step, []

    async def connect(self, timeout):
        pass

    async def get(self, member, timeout=None, **kw):
        return {"Position": self.position, "MaxStep": self.max_step, "IsMoving": False}[member]

    async def call(self, member, *args, timeout=None):
        if member == "Move":
            self.moves.append(int(args[0]))
            self.position = float(args[0])


def _service(monkeypatch, tmp_path, *, best=16500.0, success=True, offset=None, **config):
    import robofast.alpaca_client as ac
    import robofast.autofocus as afmod
    from robofast.guider import service as svc

    foc = _Focuser()
    monkeypatch.setattr(ac, "AlpacaDevice", lambda *a: foc)

    async def run(self, method, start=None):
        # The real run leaves the focuser at its best focus.
        await self.focuser.call("Move", int(best))
        return afmod.AutofocusResult("t1", method, success=success, focus=best)

    monkeypatch.setattr(afmod.Autofocus, "run", run)
    spec = {
        "focuser": "127.0.0.1:11121/0",
        "store": str(tmp_path / "f.json"),
        "config": {
            "optics": {"f_ratio": 6.5, "pixel_size": 5.86, "pixel_scale": 0.265},
            "backlash": 0,
            "poll_interval": 0.0,
            **config,
        },
    }
    if offset is not None:
        spec["fiber_focus_offset"] = offset
    s = svc.GuiderService.__new__(svc.GuiderService)
    s.config = SimpleNamespace(autofocus=spec, scope="t1", port="fau", sky_pa=None)
    s._af_focuser, s.sky_pa, s._offset_at, s._fiber_focus_state = None, None, None, None

    class Cam:
        async def expose(self, t, roi, gain):
            return SimpleNamespace(data=np.zeros((4, 4)))

    s.guider = SimpleNamespace(
        camera=Cam(), _acq_roi=lambda: None, config=SimpleNamespace(gain=None)
    )
    return s, foc


def test_zero_focus_offset_changes_nothing(monkeypatch, tmp_path):
    """The default (no key, or 0): the focuser stays at best focus, no
    extra move, and the record says so."""
    for offset in (None, 0):
        s, foc = _service(monkeypatch, tmp_path, offset=offset)
        out = asyncio.run(s.autofocus({}))
        assert out["success"] and out["focus"] == 16500.0
        assert foc.moves == [16500] and foc.position == 16500.0
        assert out["fiber_focus_offset"] == 0.0 and out["fiber_focus_offset_mm"] == 0.0
        assert out["focuser_position"] == 16500 and not out["fiber_focus_clamped"]


def test_a_focus_offset_is_applied_and_recorded(monkeypatch, tmp_path):
    s, foc = _service(monkeypatch, tmp_path, offset=300)
    out = asyncio.run(s.autofocus({}))
    assert foc.moves == [16500, 16800] and foc.position == 16800.0
    # The best focus stays the model's zero point; the position is the fiber's.
    assert out["focus"] == 16500.0 and out["fiber_focus_best"] == 16500.0
    assert out["fiber_focus_offset"] == 300.0 and out["focuser_position"] == 16800
    assert out["fiber_focus_offset_mm"] == 0.3  # um_per_step 1.0
    assert s._fiber_focus_state["focuser_position"] == 16800


def test_um_per_step_converts_the_offset_to_mm(monkeypatch, tmp_path):
    s, foc = _service(
        monkeypatch,
        tmp_path,
        offset=-200,
        optics={"f_ratio": 6.5, "pixel_size": 5.86, "pixel_scale": 0.265, "um_per_step": 2.5},
    )
    out = asyncio.run(s.autofocus({}))
    assert foc.position == 16300.0 and out["fiber_focus_offset_mm"] == -0.5


def test_a_focus_offset_past_the_travel_is_clamped_with_a_warning(monkeypatch, tmp_path, caplog):
    s, foc = _service(monkeypatch, tmp_path, best=29500.0, offset=1200, max_position=30000)
    with caplog.at_level(logging.WARNING, logger="robofast.guider.service"):
        out = asyncio.run(s.autofocus({}))
    assert foc.position == 30000.0 and out["focuser_position"] == 30000
    assert out["fiber_focus_clamped"] and "clamped to 30000" in caplog.text
    s, foc = _service(monkeypatch, tmp_path, best=100.0, offset=-600)
    out = asyncio.run(s.autofocus({}))
    assert foc.position == 0.0 and out["fiber_focus_clamped"]  # min_position default 0


def test_a_failed_autofocus_gets_no_offset(monkeypatch, tmp_path):
    s, foc = _service(monkeypatch, tmp_path, offset=300, success=False)
    out = asyncio.run(s.autofocus({}))
    assert not out["success"] and "fiber_focus_offset" not in out
    assert foc.moves == [16500] and s._fiber_focus_state is None


def test_focus_offset_endpoint_steps_from_the_last_best_focus(monkeypatch, tmp_path):
    """The sweep's ``POST /focus_offset``: each offset from the same best
    focus (not cumulative), and 0 back to it."""
    s, foc = _service(monkeypatch, tmp_path)
    asyncio.run(s.autofocus({}))
    for off in (300, 600, 0):
        out = asyncio.run(s.focus_offset(off))
        assert out["base"] == "autofocus" and foc.position == 16500.0 + off
        assert out["focuser_position"] == 16500 + off
    assert s._fiber_focus_state["fiber_focus_offset"] == 0.0
    # Without an autofocus in this service: from where the focuser is now.
    s, foc = _service(monkeypatch, tmp_path)
    foc.position = 18000.0
    out = asyncio.run(s.focus_offset(300))
    assert out["base"] == "position" and foc.position == 18300.0
    with pytest.raises(ValueError):
        asyncio.run(s.focus_offset(float("nan")))


def test_a_predicted_focus_gets_the_fiber_offset_and_leaves_the_store(monkeypatch, tmp_path):
    """``POST /focus_predicted`` (the sequencer's predict-mode skip): the
    same move and offset as after an autofocus, the anchor untouched."""
    s, foc = _service(monkeypatch, tmp_path, offset=300)
    out = asyncio.run(s.focus_predicted(16420.0))
    assert foc.position == 16720.0 and out["focuser_position"] == 16720
    assert out["fiber_focus_best"] == 16420.0 and out["predicted"] is True
    assert not (tmp_path / "f.json").exists()  # no store written: no anchor
    assert asyncio.run(s.focuser_position()) == {"position": 16720.0}
    with pytest.raises(ValueError):
        asyncio.run(s.focus_predicted(float("nan")))


def test_the_sequencer_s_values_reach_the_fau_autofocus(monkeypatch, tmp_path):
    """The FAU history had ``model_values: {}``: the guider's Autofocus got
    no values. The sequencer's (a request's ``values``) are its values now."""
    import robofast.autofocus as afmod

    seen = {}
    s, _ = _service(monkeypatch, tmp_path)

    async def run(self, method, start=None):
        seen.update(self._values())
        return afmod.AutofocusResult("t1", method, success=False)

    monkeypatch.setattr(afmod.Autofocus, "run", run)
    asyncio.run(s.autofocus({"values": {"sin:{tel}.tel.alt": 61.0, "{tel}.ota.m1_temp": None}}))
    assert seen == {"sin:{tel}.tel.alt": 61.0, "{tel}.ota.m1_temp": None}


def test_a_non_finite_configured_offset_is_refused(monkeypatch, tmp_path):
    s, _ = _service(monkeypatch, tmp_path, offset="nan")
    with pytest.raises(ValueError):
        asyncio.run(s.autofocus({}))


# -- the xy offset ------------------------------------------------------------------------


def test_fiber_offset_config_is_checked():
    assert GuideConfig.from_dict({}).fiber_offset == (0.0, 0.0)
    assert GuideConfig.from_dict({"fiber_offset": [1, -2]}).fiber_offset == (1.0, -2.0)
    for bad in ([100, 0], ["nan", 0], [1]):
        with pytest.raises((ValueError, TypeError)):
            GuideConfig.from_dict({"fiber_offset": bad})


def test_zero_fiber_offset_changes_nothing():
    g, _ = _rig(VirtualClock())
    assert g.config.target == TARGET and g.fiber_nominal == TARGET
    st = g.status()
    assert st["target"] == list(TARGET) and st["fiber"] == list(TARGET)
    assert st["fiber_nominal"] == list(TARGET) and st["fiber_offset"] == [0.0, 0.0]


def test_a_configured_fiber_offset_moves_the_setpoint_not_the_fiber():
    g, _ = _rig(VirtualClock(), config={"fiber_offset": (1.5, -2.0)})
    assert g.config.target == (321.5, 238.0) and g.fiber_nominal == TARGET
    assert g.controller.state()["target"] == pytest.approx([321.5, 238.0])
    st = g.status()
    assert st["fiber_nominal"] == list(TARGET) and st["fiber_offset"] == [1.5, -2.0]


async def test_the_star_is_guided_to_the_fiber_plus_the_offset_and_moves_while_guiding():
    clock = VirtualClock()
    g, world = _rig(
        clock,
        jitter=_seeing(rms=0.2, shake=(), drift=(0.0, 0.0)),
        config={"fiber_offset": (2.0, 0.0)},
    )
    t0 = await _guide_for(g, clock, 3.0)
    assert world.residual_rms((322.0, 240.0), t0 + 1.5, t0 + 3.0) < 0.3
    # The sweep's POST /fiber_offset while guiding: the setpoint moves, the
    # controller is kept, the fiber pixel is not.
    out = g.set_fiber_offset(0.0, -2.0)
    assert out == {
        "fiber_nominal": list(TARGET),
        "fiber_offset": [0.0, -2.0],
        "target": [320.0, 238.0],
    }
    t1 = clock.now()
    while clock.now() < t1 + 3.0:
        await clock.sleep(0.05)
    assert g.state == "guiding"
    assert world.residual_rms((320.0, 238.0), t1 + 1.5, t1 + 3.0) < 0.3
    g.set_fiber_offset(0.0, 0.0)
    assert g.config.target == TARGET
    with pytest.raises(ValueError):
        g.set_fiber_offset(80.0, 0.0)
    await g.stop()


def test_a_located_or_given_fiber_gets_the_offset():
    g, _ = _rig(VirtualClock(), config={"target": None, "fiber_offset": (0.5, 0.5)})
    assert g.config.target is None
    with pytest.raises(GuiderError):
        g.set_fiber_offset(1.0, 0.0)  # no fiber pixel yet
    g.set_fiber(300.0, 200.0)  # what locate_fiber and POST /start's target do
    assert g.fiber_nominal == (300.0, 200.0) and g.config.target == (301.0, 200.0)


def test_offset_guiding_measures_from_the_offset_fiber():
    """With offset guiding the setpoint is the offset star's position from
    the fiber: the fiber offset moves that base, not the solution."""
    from datetime import UTC, datetime

    g, _ = _rig(VirtualClock(), config={"fiber_offset": (1.0, 0.0)})

    class Off:
        update = 30.0

        def solve(self, when):
            return {"pixels": [10.0, 5.0], "east": 0.0, "north": 0.0, "pa": 0.0}

        def describe(self):
            return {}

    g.set_offset(Off(), lambda t: datetime(2026, 12, 11, tzinfo=UTC))
    assert g.fiber == (321.0, 240.0) and g.config.target == (331.0, 245.0)
    g.set_fiber_offset(-1.0, 0.0)
    assert g.fiber == (319.0, 240.0) and g.config.target == (329.0, 245.0)
    g.clear_offset()
    assert g.config.target == (319.0, 240.0)
