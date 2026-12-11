"""The sequencer homes a rotator only on evidence that it lost its position
(JDE 2026-12-11: the home search is fragile): the guider's sky-PA check
reports ``evidence`` (several significant acquisitions in a row that
agree); parked first; at most once a night per telescope (night state,
across runs); no retry; a failure is an alarm and observing goes on; the
guider is told so it checks the next acquisition (docs/guider.md,
"Rotation"). Also: each acquisition's check goes to the spectrum's record
and FITS keys."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from robofast import SequencerConfig, Timeline
from robofast.clock import NightRule
from robofast.owner import DeviceError
from robofast.plan import CalibrationPlan
from robofast.sequencer import Sequencer, TelescopeUnit

from .conftest import FAST_SEQ

RULE = NightRule("America/Phoenix")
NIGHT = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


class FakeGuider:
    def __init__(self, streak: int = 3, theta: float = 45.0) -> None:
        self.streak, self.theta = streak, theta
        self.resets = 0  # rotator_homed calls

    async def start(self, **params):
        return {}

    async def check(self) -> None:
        return None

    async def stop(self, reason: str) -> bool:
        return True

    async def status(self):
        ev = (
            {"theta_deg": self.theta, "sigma_deg": 0.5, "acquisitions": self.streak}
            if self.streak >= 3
            else None
        )
        return {"rotation": {"evidence": ev}}

    async def rotator_homed(self):
        self.resets += 1
        self.streak, self.theta = 0, 0.0
        return {}


class FakeTel:
    """The telescope grant: Park, AtPark and the PWI server's
    RotatorFindHome (refused unless parked, as the server does)."""

    def __init__(self, *, parked: bool = False, fail: bool = False) -> None:
        self.parked, self.fail = parked, fail
        self.calls: list[tuple] = []

    async def get(self, member: str):
        assert member == "AtPark"
        return self.parked

    async def call(self, member: str, *args, timeout=None):
        self.calls.append((member, *args))
        if member == "Park":
            self.parked = True
            return None
        if member == "Action" and args[0] == "RotatorFindHome":
            if not self.parked:
                raise DeviceError("RotatorFindHome: park the telescope first")
            if self.fail:
                raise DeviceError("RotatorFindHome: rotator2 still homing after 400 s (stopped)")
            return '{"port": 2, "position": "0.000"}'
        raise AssertionError(member)


def _seq(rig, path, guider, **cfg) -> Sequencer:
    unit = TelescopeUnit("t4", rig.owners["t1.telescope"], rig.owners["t1.camera"])
    unit.guider = guider
    unit.spectrum_port = "fau"
    seq = Sequencer(
        "seq",
        supervisor=rig.supervisor,
        telescopes=[unit],
        plan=CalibrationPlan(["t4"], biases=1),
        timeline=Timeline(),
        config=SequencerConfig(**{**FAST_SEQ, "rotator_home": True, **cfg}),
        clock=lambda: NIGHT,
        night_rule=RULE,
        night_state=path,
    )
    seq._restore_night()  # what every run does at its start
    return seq


def _ev(seq, what):
    return [e for e in seq.timeline.events(what, "seq")]


@pytest.fixture
async def rig(make_rig):
    r = make_rig()
    await r.start(sequencer=False)
    return r


STATE = SimpleNamespace(gen=1)


def test_rotator_home_is_off_by_default():
    assert SequencerConfig().rotator_home is False


async def test_no_evidence_no_home(rig, tmp_path):
    g = FakeGuider(streak=2)
    seq = _seq(rig, tmp_path / "ns.json", g)
    tel = FakeTel()
    assert not await seq._rotator_home_if_needed(STATE, seq.units["t4"], tel)
    assert tel.calls == [] and not _ev(seq, "rotator_home_start")


async def test_regression_20261211_confirmed_drift_parks_then_homes_once(rig, tmp_path):
    """onsky 2026-12-11: T4's rotator ~42-55 deg off on acquisition after
    acquisition. Evidence (three agreeing in a row): park, home the FAU
    port's rotator, tell the guider so it verifies the next acquisition."""
    g = FakeGuider(streak=3, theta=-42.4)
    path = tmp_path / "ns.json"
    seq = _seq(rig, path, g)
    tel = FakeTel(parked=False)
    unit = seq.units["t4"]
    assert await seq._rotator_home_if_needed(STATE, unit, tel)
    assert tel.calls == [("Park",), ("Action", "RotatorFindHome", "fau")]
    assert g.resets == 1
    assert _ev(seq, "rotator_home_start") and _ev(seq, "rotator_home_done")
    assert seq.night_state.telescope("t4").rotator_home.startswith("done")
    # The same evidence again tonight: no second home (this run) ...
    g.streak = 3
    tel.calls.clear()
    assert not await seq._rotator_home_if_needed(STATE, unit, tel)
    assert tel.calls == []
    # ... nor in the next run of the night (a restarted sequencer).
    seq2 = _seq(rig, path, g)
    assert not await seq2._rotator_home_if_needed(STATE, seq2.units["t4"], tel)
    assert tel.calls == []


async def test_a_failed_home_is_an_alarm_and_not_retried(rig, tmp_path):
    g = FakeGuider(streak=3)
    seq = _seq(rig, tmp_path / "ns.json", g)
    tel = FakeTel(parked=True, fail=True)
    unit = seq.units["t4"]
    assert not await seq._rotator_home_if_needed(STATE, unit, tel)
    assert _ev(seq, "rotator_home_failed")
    assert any("rotator home failed" in a for a in unit.alarms)
    assert g.resets == 0  # no home happened, nothing to verify
    assert seq.night_state.telescope("t4").rotator_home.startswith("failed")
    tel.calls.clear()
    assert not await seq._rotator_home_if_needed(STATE, unit, tel)
    assert tel.calls == []  # no retry


async def test_a_guider_that_does_not_answer_is_no_evidence(rig, tmp_path):
    g = FakeGuider(streak=5)

    async def broken():
        raise DeviceError("guider t4 status: timeout")

    g.status = broken
    seq = _seq(rig, tmp_path / "ns.json", g)
    tel = FakeTel()
    assert not await seq._rotator_home_if_needed(STATE, seq.units["t4"], tel)
    assert tel.calls == [] and seq.night_state.telescope("t4").rotator_home is None


async def test_each_acquisitions_sky_pa_check_goes_to_the_record_and_fits(rig, tmp_path):
    seq = _seq(rig, tmp_path / "ns.json", FakeGuider())
    unit = seq.units["t4"]
    rec = {
        "theta_deg": 42.1,
        "theta_vs_config_deg": 42.1,
        "sigma_deg": 0.8,
        "skypa_measured_deg": 127.1,
        "skypa_config_deg": 85.0,
        "significant": True,
    }
    seq._acquired(unit, {"method": "brightest", "stars": 3}, rec)
    assert unit.acquisition["rotation"] == rec and unit.acquisition["method"] == "brightest"
    vals = {k: seq.registry.get(f"t4.{k}") for k in ("acq.dpa", "acq.dpa_err", "acq.skypa")}
    assert [getattr(v, "value", v) for v in vals.values()] == [42.1, 0.8, 127.1]
