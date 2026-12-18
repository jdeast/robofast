"""The sequencer's guider hook: start on target for ``guide`` observations,
check before each exposure, stop when the observation ends and before every
park; a guider failure is that telescope's ordinary error."""

from __future__ import annotations

import asyncio
from pathlib import Path

from robofast.guider.base import AcquisitionFailed, GuiderError
from robofast.plan import StaticPlan
from robofast.request_model import Configuration
from robofast.testing.checks import wait_until


class FakeGuider:
    """Records calls into the rig's timeline (so their order against the
    telescope's commands can be checked)."""

    def __init__(self, timeline, *, fail_start=None, fail_check_after=None, fail_cls=GuiderError):
        self.timeline = timeline
        self.fail_start = fail_start
        self.fail_cls = fail_cls
        self.fail_check_after = fail_check_after
        self.calls: list[tuple[str, object]] = []
        self.guiding = False
        self.checks = 0

    def _log(self, what, **detail):
        self.calls.append((what, detail))
        self.timeline.event("guider", what, **detail)

    async def start(self, **params):
        self._log("start", **params)
        if self.fail_start:
            raise self.fail_cls(self.fail_start)
        self.guiding = True

    async def check(self):
        self.checks += 1
        self._log("check")
        if self.fail_check_after is not None and self.checks > self.fail_check_after:
            raise GuiderError("guider t1: failed: star lost 4 times")

    async def stop(self, reason):
        self._log("stop", reason=reason)
        self.guiding = False
        return True


def _events(rig, what, source="seq"):
    return rig.timeline.events(what, source)


async def _run(rig, timeout=10):
    """The night, until it ends or its telescope sits out until let back in
    (max_consecutive_errors 1 here: the first error)."""
    await rig.start()
    await rig.until_over(timeout)


async def test_guided_observation_starts_checks_and_stops_the_guider(make_rig):
    plan = StaticPlan(
        [
            {"name": "x", "exptime": 0.1, "count": 3, "guide": True},
            {"name": "y", "exptime": 0.1, "count": 1},
        ],
        ["t1"],
    )
    rig = make_rig(plan=plan)
    g = rig.sequencer.units["t1"].guider = FakeGuider(rig.timeline)
    await _run(rig)
    assert plan.history == [("t1", "x", "complete", 3), ("t1", "y", "complete", 1)]
    kinds = [c[0] for c in g.calls]
    # The startup cleanup stops it (a crashed predecessor may have left it
    # guiding); then start, a check per exposure, stop at the end of x; y is
    # not guided; the final cleanup stops it again (idempotent) before
    # parking.
    assert kinds == ["stop", "start", "check", "check", "check", "stop", "stop"]
    assert g.calls[0][1]["reason"] == g.calls[-1][1]["reason"] == "cleanup"
    assert g.calls[5][1]["reason"] == "observation ended"
    on_target = _events(rig, "on_target")[0].t
    start = _events(rig, "start", "guider")[0].t
    first_exposure = _events(rig, "exposure_started")[0].t
    assert on_target < start < first_exposure
    assert "dec" in g.calls[1][1]
    stop = _events(rig, "stop", "guider")[1].t
    assert stop < _events(rig, "exposure_started")[3].t  # before y's exposure (and slew)


async def test_cleanup_stops_the_guider_before_parking(make_rig):
    plan = StaticPlan([{"name": "x", "exptime": 1.0, "count": 50, "guide": True}], ["t1"])
    rig = make_rig(plan=plan)
    g = rig.sequencer.units["t1"].guider = FakeGuider(rig.timeline)
    await rig.start()
    await wait_until(lambda: g.guiding and rig.exposing(), 10, what="guiding and exposing")
    rig.weather.set_safe(False)
    await wait_until(lambda: rig.timeline.events("lease_released"), 10)
    stops = [e for e in rig.timeline.events("stop", "guider")]
    parks = rig.timeline.commands("t1.telescope", outcome="sent")
    parks = [e for e in parks if e.what == "Park"]
    assert stops and parks
    assert min(e.t for e in stops) < parks[0].t
    assert not g.guiding


async def test_guide_without_a_guider_is_unsupported(make_rig):
    plan = StaticPlan([{"name": "x", "exptime": 0.1, "count": 1, "guide": True}], ["t1"])
    rig = make_rig(plan=plan, seq=dict(max_consecutive_errors=1))
    await _run(rig)
    why = _events(rig, "observation_unsupported")[0].detail["reason"]
    assert "has no guider" in why
    assert not _events(rig, "telescope_error")
    assert rig.cams[0].exposures_started == 0 and plan.history[0][2] == "unsupported"


async def test_guider_failing_to_acquire_is_the_telescopes_error(make_rig):
    plan = StaticPlan([{"name": "x", "exptime": 0.1, "count": 1, "guide": True}], ["t1"])
    rig = make_rig(plan=plan, seq=dict(max_consecutive_errors=1))
    g = rig.sequencer.units["t1"].guider = FakeGuider(rig.timeline, fail_start="no star found")
    await _run(rig)
    assert "no star found" in _events(rig, "telescope_error")[0].detail["error"]
    assert rig.cams[0].exposures_started == 0
    assert rig.parked()
    assert [c[0] for c in g.calls][-1] == "stop"


async def test_regression_20261215_a_guider_failing_mid_observation_is_restarted_on_the_target(
    make_rig,
):
    """MINERVA T4, 2026-12-15: a guider that gave up mid-observation ("star
    lost 4 times") ended it, and the telescope backed off. JDE: "we
    shouldn't just give up, we should restart the acquisition". The guider
    is started again on the same target and the observation completes."""
    plan = StaticPlan([{"name": "x", "exptime": 0.1, "count": 5, "guide": True}], ["t1"])
    rig = make_rig(plan=plan, seq=dict(max_consecutive_errors=1))
    g = rig.sequencer.units["t1"].guider = FakeGuider(rig.timeline, fail_check_after=2)
    real_start = g.start

    async def start(**params):
        if g.checks:
            g.fail_check_after = None  # the restart guides again
        await real_start(**params)

    g.start = start
    await _run(rig)
    assert plan.history == [("t1", "x", "complete", 5)]
    assert not _events(rig, "telescope_error")
    [lost] = _events(rig, "guide_lost")
    assert "star lost" in lost.detail["error"]
    [restarted] = _events(rig, "guide_restarted")
    assert restarted.detail["target"] == "x" and restarted.detail["failures"] == 0
    starts = [c[1] for c in g.calls if c[0] == "start"]
    assert len(starts) == 2 and starts[0] == starts[1]  # the same target
    # Stopped, then started again, before the third exposure.
    assert _events(rig, "exposure_started")[1].t < restarted.t
    assert restarted.t < _events(rig, "exposure_started")[2].t


async def test_a_guider_that_cannot_be_restarted_is_the_telescopes_error(make_rig):
    plan = StaticPlan([{"name": "x", "exptime": 0.1, "count": 5, "guide": True}], ["t1"])
    rig = make_rig(plan=plan, seq=dict(max_consecutive_errors=1, guide_restarts=2))
    g = rig.sequencer.units["t1"].guider = FakeGuider(rig.timeline, fail_check_after=2)
    real_check = g.check

    async def check():
        try:
            await real_check()
        except GuiderError:
            g.fail_start = "no star found"  # the clouds stay
            raise

    g.check = check
    await _run(rig)
    error = _events(rig, "telescope_error")[0].detail["error"]
    assert "star lost" in error and "2 failed restarts in a row" in error
    assert len(_events(rig, "guide_restart_failed")) == 2
    assert plan.history == [("t1", "x", "failed", 2)]
    assert not g.guiding and rig.parked()


async def test_restarts_that_do_not_hold_still_give_up(make_rig):
    """A restart that guides, only for its guider to give up again within
    guide_restart_hold, counts as failed: no endless restarts."""
    plan = StaticPlan([{"name": "x", "exptime": 0.1, "count": 8, "guide": True}], ["t1"])
    rig = make_rig(plan=plan, seq=dict(max_consecutive_errors=1, guide_restarts=3))
    rig.sequencer.units["t1"].guider = FakeGuider(rig.timeline, fail_check_after=2)
    await _run(rig)
    assert "3 failed restarts in a row" in _events(rig, "telescope_error")[0].detail["error"]
    assert [e.detail["failures"] for e in _events(rig, "guide_restarted")] == [0, 1, 2]
    assert plan.history == [("t1", "x", "failed", 5)]


async def test_guide_restarts_zero_keeps_the_old_behaviour(make_rig):
    plan = StaticPlan([{"name": "x", "exptime": 0.1, "count": 5, "guide": True}], ["t1"])
    rig = make_rig(plan=plan, seq=dict(max_consecutive_errors=1, guide_restarts=0))
    g = rig.sequencer.units["t1"].guider = FakeGuider(rig.timeline, fail_check_after=2)
    await _run(rig)
    assert "star lost" in _events(rig, "telescope_error")[0].detail["error"]
    assert plan.history == [("t1", "x", "failed", 2)]
    assert not _events(rig, "guide_restarted")
    assert not g.guiding and rig.parked()


def test_configuration_guide_flag_round_trips():
    d = {
        "id": "c1",
        "target": {"type": "ICRS", "name": "HD 1", "ra": 150.0, "dec": 20.0},
        "instrument_configs": [{"exposure_time": 30, "exposure_count": 2}],
        "guiding_config": {"mode": "ON"},
    }
    c = Configuration.from_dict(d, "c")
    assert c.guide and c.to_dict()["guiding_config"] == {"mode": "ON"}
    off = Configuration.from_dict({**d, "guiding_config": {"mode": "OFF"}}, "c")
    assert not off.guide and off.to_dict()["guiding_config"] == {"mode": "OFF"}


def test_sequencer_service_builds_a_guider_client():
    from robofast.guider.service import GuiderRemote
    from robofast.sequencer_service import build_units
    from robofast.timeline import Timeline

    entry = {"telescope": "127.0.0.1:1", "camera": "127.0.0.1:1"}
    units = build_units(
        {
            "telescopes": {
                "t1": entry,
                "t2": {**entry, "guider": {"url": "http://127.0.0.1:8140", "acquire_timeout": 60}},
            }
        },
        Timeline(),
        1.0,
    )
    t1, t2 = units
    assert t1.guider is None
    assert isinstance(t2.guider, GuiderRemote)
    assert t2.guider.scope == "t2" and t2.guider.acquire_timeout == 60


async def test_an_offset_guided_observation_hands_the_guider_its_offset(make_rig):
    offset = {"star": {"east": 20.0, "north": -5.0}, "target": {"ra": 150.0, "dec": 20.0}}
    plan = StaticPlan(
        [{"name": "x", "exptime": 0.1, "count": 1, "guide": True, "guide_offset": offset}],
        ["t1"],
    )
    rig = make_rig(plan=plan)
    g = rig.sequencer.units["t1"].guider = FakeGuider(rig.timeline)
    await _run(rig)
    start = next(d for what, d in g.calls if what == "start")
    assert start["offset_guide"] == offset
    import pytest

    from robofast.plan import Observation

    with pytest.raises(ValueError, match="guide_offset without guide"):
        Observation(name="y", guide_offset=offset)


def test_configuration_offset_guiding_round_trips():
    import pytest

    base = {
        "id": "c1",
        "target": {"type": "ICRS", "name": "HD 1", "ra": 150.0, "dec": 20.0},
        "instrument_configs": [{"exposure_time": 30, "exposure_count": 2}],
    }
    gc = {"mode": "ON", "extra_params": {"guide": "offset", "offset_star": {"east": 3, "north": 4}}}
    c = Configuration.from_dict({**base, "guiding_config": gc}, "c")
    assert c.guide_on == "offset" and c.offset_star == {"east": 3, "north": 4}
    assert c.to_dict()["guiding_config"] == gc
    c = Configuration.from_dict(
        {**base, "guiding_config": {"mode": "ON", "extra_params": {"guide": "offset"}}}, "c"
    )
    assert c.offset_star is None  # the guider picks it from the catalog
    for extra, why in (
        ({"guide": "sideways"}, "expected one of"),
        ({"offset_star": "auto"}, "only with guide 'offset'"),
        ({"guide": "offset", "offset_star": {"x": 1}}, "offset_star: offset star"),
        ({"guide": "offset", "bogus": 1}, "unknown"),
    ):
        with pytest.raises(ValueError, match=why):
            Configuration.from_dict(
                {**base, "guiding_config": {"mode": "ON", "extra_params": extra}}, "c"
            )


async def test_regression_20261211_a_failed_acquisition_fails_the_target_not_the_telescope(
    make_rig,
):
    # onsky1210: HIP9724 was outside T4's FAU field. Each try ran the guider
    # recovery ladder (reconnect, then restart the camera) and counted
    # towards giving T4 up for the night. Now the target fails (the plan
    # retries or skips it, as legacy fauguide's skiponfail); the telescope
    # carries on: no recovery, no error backoff, no give-up count.
    plan = StaticPlan([{"name": "x", "exptime": 0.1, "count": 1, "guide": True}], ["t1"])
    rig = make_rig(plan=plan, seq=dict(max_consecutive_errors=1))
    g = rig.sequencer.units["t1"].guider = FakeGuider(
        rig.timeline,
        fail_start="guider t4: not guiding after 180.0 s (acquiring: )",
        fail_cls=AcquisitionFailed,
    )
    real_start = g.start

    async def once(**params):
        try:
            await real_start(**params)
        finally:
            g.fail_start = None  # the next try finds the star

    g.start = once
    await _run(rig)
    assert not _events(rig, "telescope_error") and not _events(rig, "recovery_start")
    assert _events(rig, "acquisition_failed")[0].detail["in_a_row"] == 1
    assert plan.history == [("t1", "x", "failed", 0), ("t1", "x", "complete", 1)]


async def test_acquisitions_failing_in_a_row_become_the_telescopes_error(make_rig):
    class SkipFailed(StaticPlan):  # as the dispatcher: a failed target is not retried at once
        def report(self, telescope, obs, outcome, frames, files=None):
            super().report(telescope, obs, outcome, frames, files)
            if outcome == "failed":
                self.queues[telescope].popleft()

    obs = [{"name": f"x{i}", "exptime": 0.1, "count": 1, "guide": True} for i in range(3)]
    plan = SkipFailed(obs, ["t1"])
    rig = make_rig(plan=plan, seq=dict(max_consecutive_errors=1, max_acquisition_failures=2))
    rig.sequencer.units["t1"].guider = FakeGuider(
        rig.timeline, fail_start="no star found", fail_cls=AcquisitionFailed
    )
    await _run(rig)
    errors = _events(rig, "telescope_error")
    assert len(errors) == 1 and "of 2 targets in a row" in errors[0].detail["error"]


async def test_regression_20261217_acquisitions_failing_in_a_row_climb_the_guiders_ladder(
    make_rig,
):
    # Night 2026-12-17: T2's guide camera kept a 192 px window for 4.6 h;
    # every acquisition found no star, the error matched no device, and
    # the telescope only backed off. Now the guider's ladder takes it: its
    # reconnect reopens the camera (which sets its window again).
    from robofast.recovery import RecoveryLadder

    async def no_sleep(s):
        await asyncio.sleep(0)

    class SkipFailed(StaticPlan):
        def report(self, telescope, obs, outcome, frames, files=None):
            super().report(telescope, obs, outcome, frames, files)
            if outcome == "failed":
                self.queues[telescope].popleft()

    obs = [{"name": f"x{i}", "exptime": 0.1, "count": 1, "guide": True} for i in range(3)]
    plan = SkipFailed(obs, ["t1"])
    rig = make_rig(
        plan=plan,
        seq=dict(max_consecutive_errors=3, max_acquisition_failures=2, error_backoff=0.1),
    )
    unit = rig.sequencer.units["t1"]
    g = unit.guider = FakeGuider(
        rig.timeline, fail_start="no star found", fail_cls=AcquisitionFailed
    )
    reconnects = []

    async def reconnect():
        reconnects.append(1)
        g.fail_start = None  # the camera's window is right again

    async def status():
        return {"state": "idle"}

    g.reconnect, g.status = reconnect, status
    unit.recovery = RecoveryLadder.from_config(
        "t1", {"guider": {"steps": ["reconnect"], "verify_timeout": 0.05}}, sleep=no_sleep
    )
    await _run(rig)
    [done] = _events(rig, "recovery_done")
    assert done.detail["device"] == "guider" and done.detail["recovered"]
    assert reconnects == [1] and plan.history[-1] == ("t1", "x2", "complete", 1)


async def test_the_guider_client_tells_a_failed_acquisition_from_a_broken_guider():
    from robofast.guider.service import acquisition_reason

    assert acquisition_reason("acquisition failed: no star found")
    assert acquisition_reason("not converging")
    assert not acquisition_reason("camera did not reopen")
    assert not acquisition_reason(None)


def _acq_sample():
    return {
        "when": "2026-12-11T09:05:46+00:00",
        "star_px": [800.0, 640.0],
        "target_px": [879.0, 675.0],
        "correction": [30.0, -40.0],
        "correction_units": "arcsec",
        "sky_pa": {"ra": 9.5, "dec": 51.7, "ha": -1.2, "lat": 31.68, "rotator": 2.0,
                   "skypa": 109.4},
        "port": "fau",
        "target_radec": [142.5, 51.7],
        "pointing_offset_altaz": None,
        "converged": True,
        "iterations": 2,
    }  # fmt: skip


async def test_each_acquisition_is_kept_as_a_pointing_sample(make_rig, tmp_path):
    # docs/pointing_model.md, "Acquisition samples": recorded, never applied.
    from robofast.pointmodel import SampleLog

    plan = StaticPlan([{"name": "x", "exptime": 0.1, "count": 1, "guide": True}], ["t1"])
    rig = make_rig(plan=plan)
    g = rig.sequencer.units["t1"].guider = FakeGuider(rig.timeline)
    rig.sequencer.acquisition_samples = SampleLog(tmp_path)
    real_start = g.start

    async def start(**params):
        await real_start(**params)
        return {"state": "guiding", "acquisition_sample": _acq_sample()}

    g.start = start
    await _run(rig)
    assert plan.history == [("t1", "x", "complete", 1)]
    (ev,) = _events(rig, "acquisition_sample")
    assert ev.detail["target"] == "x" and ev.detail["rotator"] == 2.0
    (path,) = tmp_path.rglob("samples.jsonl")
    (s,) = SampleLog(tmp_path).read("t1", path.parent.name)
    assert s.source == "acquisition" and abs(s.error_arcsec - 50.0) < 0.1


async def test_a_broken_acquisition_sample_never_fails_the_observation(make_rig):
    class Broken:
        def append(self, sample):
            raise OSError("disk full")

    plan = StaticPlan(
        [
            {"name": "x", "exptime": 0.1, "count": 1, "guide": True},
            {"name": "y", "exptime": 0.1, "count": 1, "guide": True},
        ],
        ["t1"],
    )
    rig = make_rig(plan=plan)
    g = rig.sequencer.units["t1"].guider = FakeGuider(rig.timeline)
    rig.sequencer.acquisition_samples = Broken()
    real_start = g.start
    returns = iter([{"acquisition_sample": _acq_sample()}, {"acquisition_sample": {"sky_pa": 5}}])

    async def start(**params):
        await real_start(**params)
        return next(returns, None)

    g.start = start
    await _run(rig)
    assert plan.history == [("t1", "x", "complete", 1), ("t1", "y", "complete", 1)]
    assert not _events(rig, "telescope_error")


def test_acquisition_samples_go_next_to_the_status_file_by_default(tmp_path):
    from robofast.sequencer_service import acquisition_samples_path

    assert acquisition_samples_path({"status_file": "run/status.json"}, tmp_path) == (
        tmp_path / "run/pointing-samples"
    )
    assert acquisition_samples_path({"status_file": "s.json", "acquisition_samples": False}) is None
    assert acquisition_samples_path({}) is None
    assert acquisition_samples_path({"acquisition_samples": "/x"}, tmp_path) == Path("/x")
