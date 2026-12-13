"""The sequencer homes a rotator only on evidence that it lost its position
(JDE 2026-12-11: the home search is fragile): the guider's sky-PA check
reports ``evidence`` (several significant acquisitions in a row that
agree); parked first; at most once a night per telescope (night state,
across runs); no retry; a failure is an alarm and observing goes on; the
guider is told so it checks the next acquisition (docs/guider.md,
"Rotation"). Also: each acquisition's check goes to the spectrum's record
and FITS keys."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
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
NEXT_NIGHT = NIGHT + timedelta(days=1)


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


def _seq(rig, path, guider, when=NIGHT, **cfg) -> Sequencer:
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
        clock=lambda: when,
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
    assert any("rotator_home_failed" in a for a in unit.alarms)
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


# -- no homing loops, ever (JDE 2026-12-11) ----------------------------------

OFF = {"theta_vs_config_deg": 41.0, "sigma_deg": 0.7, "significant": True}
FIXED = {"theta_vs_config_deg": 0.8, "sigma_deg": 0.7, "significant": False}


def _guard(seq, tel="t4"):
    return seq.rotator_home_guard.state(tel)


async def test_a_failed_home_disables_homing_across_restarts_and_nights(rig, tmp_path):
    path = tmp_path / "ns.json"
    seq = _seq(rig, path, FakeGuider(streak=3))
    tel = FakeTel(parked=True, fail=True)
    assert not await seq._rotator_home_if_needed(STATE, seq.units["t4"], tel)
    dis = _guard(seq)["disabled"]
    assert dis["alarm"] == "rotator_home_failed" and dis["since"].startswith("2026-12-11")
    [ev] = _ev(seq, "rotator_home_failed")
    assert ev.detail["level"] == "alarm"
    assert any("disabled until an operator" in a for a in seq.units["t4"].alarms)
    tel = FakeTel(parked=True)  # it would work now: still never tried
    # A restarted sequencer (or a guider restart: fresh evidence), tonight ...
    seq2 = _seq(rig, path, FakeGuider(streak=4))
    assert not await seq2._rotator_home_if_needed(STATE, seq2.units["t4"], tel)
    # ... and the next night, also after a recovery-ladder power cycle
    # reset the unit's in-memory flag.
    seq3 = _seq(rig, path, FakeGuider(streak=5), when=NEXT_NIGHT)
    seq3.units["t4"].rotator_home_done = False
    assert not await seq3._rotator_home_if_needed(STATE, seq3.units["t4"], tel)
    assert tel.calls == []
    assert _guard(seq3)["disabled"]["alarm"] == "rotator_home_failed"


async def test_still_off_after_a_home_is_skypa_offset_changed_and_disables(rig, tmp_path):
    path = tmp_path / "ns.json"
    g = FakeGuider(streak=3, theta=41.0)
    seq = _seq(rig, path, g)
    unit = seq.units["t4"]
    assert await seq._rotator_home_if_needed(STATE, unit, FakeTel(parked=True))
    assert _guard(seq)["pending_verify"]
    seq._acquired(unit, {"method": "brightest"}, OFF)  # the next acquisition
    assert _ev(seq, "skypa_offset_changed")
    assert _guard(seq)["disabled"]["alarm"] == "skypa_offset_changed"
    assert "recalibrate rotator_offset" in _guard(seq)["disabled"]["reason"]
    tel = FakeTel(parked=True)
    seq2 = _seq(rig, path, FakeGuider(streak=3, theta=41.0), when=NEXT_NIGHT)
    assert not await seq2._rotator_home_if_needed(STATE, seq2.units["t4"], tel)
    assert tel.calls == []


async def test_a_home_that_fixed_it_is_verified_and_homing_stays_on(rig, tmp_path):
    path = tmp_path / "ns.json"
    seq = _seq(rig, path, FakeGuider(streak=3))
    unit = seq.units["t4"]
    assert await seq._rotator_home_if_needed(STATE, unit, FakeTel(parked=True))
    seq._acquired(unit, None, FIXED)
    assert _ev(seq, "rotator_home_verified")
    assert _guard(seq) == {"disabled": None, "in_progress": None, "pending_verify": None}
    # Weeks later a new drift may be homed again (once that night).
    seq2 = _seq(rig, path, FakeGuider(streak=3), when=NEXT_NIGHT)
    assert await seq2._rotator_home_if_needed(STATE, seq2.units["t4"], FakeTel(parked=True))


async def test_evidence_again_before_the_home_was_verified_disables(rig, tmp_path):
    """A guider restart lost the post-home check: the evidence coming back
    means the home did not fix it. No second home in any path."""
    path = tmp_path / "ns.json"
    seq = _seq(rig, path, FakeGuider(streak=3))
    assert await seq._rotator_home_if_needed(STATE, seq.units["t4"], FakeTel(parked=True))
    tel = FakeTel(parked=True)
    seq2 = _seq(rig, path, FakeGuider(streak=3), when=NEXT_NIGHT)
    assert not await seq2._rotator_home_if_needed(STATE, seq2.units["t4"], tel)
    assert tel.calls == []
    assert _guard(seq2)["disabled"]["alarm"] == "rotator_home_unverified"


async def test_a_home_that_never_finished_disables(rig, tmp_path):
    """The process died during the home: it is not tried again."""
    path = tmp_path / "ns.json"
    seq = _seq(rig, path, FakeGuider(streak=3))
    seq.rotator_home_guard.started("t4")  # ... and nothing after
    tel = FakeTel(parked=True)
    seq2 = _seq(rig, path, FakeGuider(streak=3), when=NEXT_NIGHT)
    assert not await seq2._rotator_home_if_needed(STATE, seq2.units["t4"], tel)
    assert tel.calls == []
    assert _guard(seq2)["disabled"]["alarm"] == "rotator_home_interrupted"


async def test_while_disabled_the_check_still_reaches_the_record(rig, tmp_path):
    seq = _seq(rig, tmp_path / "ns.json", FakeGuider())
    seq.rotator_home_guard.disable("t4", "test", "rotator_home_failed")
    unit = seq.units["t4"]
    seq._acquired(unit, None, OFF)
    assert unit.acquisition["rotation"] == OFF
    assert seq.registry.get("t4.acq.pa_mismatch") is not None


async def test_the_operator_re_enables_homing_logged(rig, tmp_path):
    from robofast.console.hold import OperatorHold
    from robofast.rotator_home_guard import main

    path = tmp_path / "ns.json"
    seq = _seq(rig, path, FakeGuider(streak=3))
    assert not await seq._rotator_home_if_needed(
        STATE, seq.units["t4"], FakeTel(parked=True, fail=True)
    )
    hold = OperatorHold(seq.plan, ["t4"], tmp_path / "ctl")
    hold.set_operator_hooks(enable_rotator_home=seq.enable_rotator_home)
    with pytest.raises(ValueError, match="reason"):
        hold.apply({"action": "enable_rotator_home", "telescopes": ["t4"], "operator": "jde"})
    out = hold.apply(
        {
            "action": "enable_rotator_home",
            "telescopes": ["t4"],
            "operator": "jde",
            "reason": "rotator re-homed by hand, sky PA checked",
        }
    )
    assert out["ok"] and out["was_disabled"] == {"t4": True}
    assert _guard(seq)["disabled"] is None
    assert len(_ev(seq, "rotator_home_enabled")) == 1
    entry = seq.rotator_home_guard.read()["log"][-1]
    assert entry["action"] == "enabled" and entry["operator"] == "jde"
    assert entry["was"]["alarm"] == "rotator_home_failed"
    # Next night it may home again on new evidence.
    seq2 = _seq(rig, path, FakeGuider(streak=3), when=NEXT_NIGHT)
    assert await seq2._rotator_home_if_needed(STATE, seq2.units["t4"], FakeTel(parked=True))
    # The shell's way, too (needs who and why).
    guard_file = str(seq.rotator_home_guard.path)
    seq2.rotator_home_guard.disable("t4", "test", "skypa_offset_changed")
    with pytest.raises(SystemExit):
        main([guard_file, "enable", "t4", "--operator", "jde"])
    assert main([guard_file, "enable", "t4", "--operator", "jde", "--reason", "fixed"]) == 0
    assert seq2.rotator_home_guard.state("t4")["disabled"] is None


async def test_without_a_guard_file_never_homes(rig, tmp_path):
    seq = _seq(rig, None, FakeGuider(streak=3))
    tel = FakeTel(parked=True)
    assert seq.rotator_home_guard is None
    assert not await seq._rotator_home_if_needed(STATE, seq.units["t4"], tel)
    assert tel.calls == []
