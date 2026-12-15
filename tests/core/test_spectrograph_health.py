"""The sequencer and the spectrograph's health, the console's holds and its
single-telescope park (fakes; docs/rv_night.md, docs/console.md):

* a spectrograph that keeps failing is marked down (an alarm), the plan
  stops getting spectra, imaging goes on, and no telescope burns its
  give-up counter on it; a recovery check or the operator's clear brings it
  back;
* a spectrograph busy with another job (another enclosure) re-queues the
  spectrum, nobody's error;
* a held telescope is not waited for by a leader;
* the console parks one telescope now, never touching the roof; with no
  generation running it parks an unparked telescope and leaves a parked
  one alone;
* while a lease waits, a telescope found not parked (held ones too) is
  parked, never one under manual control (night 2026-12-14/15).
"""

from __future__ import annotations

import asyncio

import pytest

from robofast.console.hold import OperatorHold, send_command
from robofast.devices.kiwispec_client import KiwiSpecBusy
from robofast.plan import CalibrationPlan, Observation, StaticPlan
from robofast.sequencer import SpectrographRestart
from robofast.testing.checks import wait_until

from .test_rv_spectra import FakeSpectrograph, events, run_to_end, rv_rig, spectrum_target

pytestmark = pytest.mark.virtual_time

IMAGE = {"name": "field", "exptime": 0.2, "count": 1, "ra_hours": 1.0, "dec_deg": 10.0}


class SpecPlan:
    """Spectra for t1 while the spectrograph is available, then one image;
    nothing for t2 (a minimal stand-in for the dispatch scheduler)."""

    def __init__(self, spectra: int = 6) -> None:
        self.available = True
        self.calls: list[tuple[bool, str]] = []
        self.history: list[tuple[str, str, str]] = []
        self.spectra_left = spectra
        self.imaged = False

    async def next_observation(self, telescope):
        if telescope != "t1":
            return None
        if self.available and self.spectra_left > 0:
            self.spectra_left -= 1
            return Observation.from_dict(spectrum_target(f"rv{self.spectra_left}", feed=["t1"]))
        if not self.imaged:
            self.imaged = True
            return Observation.from_dict(IMAGE)
        return None

    async def peek(self, telescope):
        if telescope != "t1":
            return None
        if self.available and self.spectra_left > 0:
            return Observation.from_dict(spectrum_target(f"rv{self.spectra_left - 1}", feed=["t1"]))
        return None if self.imaged else Observation.from_dict(IMAGE)

    def report(self, telescope, obs, outcome, frames, files=None):
        self.history.append((telescope, obs.name, outcome))

    def set_spectrograph_available(self, available, reason=""):
        self.available = available
        self.calls.append((available, reason))


class FailingSpectrograph(FakeSpectrograph):
    """Every job fails; ``status`` answers with alarms until ``healthy``."""

    def __init__(self, timeline) -> None:
        super().__init__(timeline)
        self.fail_next = "SI Image not answering"
        self.healthy = False

    async def status(self, refresh=False):
        return {"job": None, "alarms": [] if self.healthy else ["ccd_temp: timeout"]}


def health_rig(make_rig, tmp_path, plan, **seq):
    rig = rv_rig(make_rig, tmp_path, plan, seq=dict(spectrograph_max_failures=2, **seq))
    rig.spec = rig.sequencer.spectrograph = FailingSpectrograph(rig.timeline)
    return rig


async def test_a_failing_spectrograph_is_marked_down_and_imaging_goes_on(make_rig, tmp_path):
    plan = SpecPlan()
    rig = health_rig(make_rig, tmp_path, plan, spectrograph_recovery_interval=60.0)
    await run_to_end(rig)
    seq = rig.sequencer
    errors = events(rig, "spectrograph_error")
    assert [e.detail["failures"] for e in errors] == [1, 2]
    [down] = events(rig, "spectrograph_down")
    assert down.detail["level"] == "critical"
    assert seq.spectrograph_down and "2 faults in a row" in seq.spectrograph_down
    assert plan.calls and plan.calls[0][0] is False
    # The spectra were re-queued, not failed; then the image was taken.
    assert [h[2] for h in plan.history] == ["interrupted", "interrupted", "complete"]
    assert plan.history[-1][1] == "field"
    # Not the telescope's fault: no error, no backoff, no give-up.
    assert not events(rig, "telescope_error")
    assert not events(rig, "telescope_backoff")
    assert all(not u.gave_up and u.consecutive_errors == 0 for u in seq.units.values())


async def test_the_recovery_check_brings_the_spectrograph_back(make_rig, tmp_path):
    plan = SpecPlan(spectra=3)
    rig = health_rig(make_rig, tmp_path, plan, spectrograph_recovery_interval=0.2)
    plan.imaged = True  # nothing else to do: t1 idles until the spectrograph is back

    async def idle_then(telescope, inner=plan.next_observation):
        obs = await inner(telescope)
        if obs is None and telescope == "t1" and not plan.available:
            from robofast.plan import Idle

            return Idle(0.2, "waiting for the spectrograph")
        return obs

    plan.next_observation = idle_then
    await rig.start()
    await wait_until(lambda: events(rig, "spectrograph_down"), 10, what="marked down")
    await asyncio.sleep(0.5)
    assert not events(rig, "spectrograph_up")  # the check fails while it alarms
    checks = events(rig, "spectrograph_check")
    assert checks and not checks[-1].detail["ok"]
    rig.spec.healthy, rig.spec.fail_next = True, None
    await asyncio.wait_for(asyncio.shield(rig.tasks[-1]), 20)
    [up] = events(rig, "spectrograph_up")
    assert up.detail["why"] == "recovery check passed"
    assert plan.calls[-1][0] is True
    # A spectrum, taken once it was back.
    assert [r["object"] for r in rig.sequencer.spectrum_records] == ["rv0"]


async def test_the_operator_clears_a_spectrograph_marked_down(make_rig, tmp_path):
    inner = SpecPlan(spectra=2)
    plan = OperatorHold(inner, ["t1", "t2"], tmp_path / "control")
    rig = health_rig(
        make_rig,
        tmp_path,
        plan,
        spectrograph_recovery_interval=60.0,
        spectrograph_auto_recover=False,
    )
    await run_to_end(rig)
    assert rig.sequencer.spectrograph_down is not None
    send_command(tmp_path / "control", "clear_spectrograph", [], operator="jde", reason="fixed")
    [result] = plan.take_in()
    assert result["ok"] is True
    assert rig.sequencer.spectrograph_down is None
    [up] = events(rig, "spectrograph_up")
    assert "cleared by jde" in up.detail["why"]
    assert inner.calls[-1] == (True, up.detail["why"])


#: Timeouts this test never reaches. Its claim is about the busy answer, not
#: about the wall clock; with the rig's fast safety timings (weather stale
#: after 0.6 s, a lease lost if not renewed within 1 s) a loaded host that
#: starves the event loop for a second closed the roof between the two
#: spectra, so the second was interrupted too (15 of 16 parallel runs). A
#: weather read or lease renewal that is late here is the host, not the
#: sequencer; the supervisor's own timeouts are test_safety's subject.
NO_WALL_CLOCK = dict(
    safety=dict(stale_after=3600.0, lease_ttl=3600.0),
    seq=dict(spectrum_ready_timeout=3600.0, spectrum_margin=3600.0),
)


async def test_a_busy_spectrograph_requeues_the_spectrum(make_rig, tmp_path):
    plan = SpecPlan(spectra=2)
    plan.imaged = True
    rig = rv_rig(make_rig, tmp_path, plan, **NO_WALL_CLOCK)
    expose = rig.spec.expose
    busy = [1]

    async def maybe_busy(**frame):
        if busy:
            busy.pop()
            raise KiwiSpecBusy("POST /expose: busy (job 7) for the 600 s this request waited")
        return await expose(**frame)

    rig.spec.expose = maybe_busy
    await run_to_end(rig, timeout=120.0)  # a hang guard only
    assert [h[2] for h in plan.history] == ["interrupted", "complete"]
    [b] = events(rig, "spectrograph_busy")
    assert "busy" in b.detail["error"]
    assert not events(rig, "spectrograph_error") and not events(rig, "telescope_error")


async def test_regression_20261211_a_queued_spectrum_is_withdrawn_when_its_feed_drops(
    make_rig, tmp_path
):
    # onsky 2026-12-11: both telescopes of Aqawan 1's feed dropped out while
    # its expose request waited behind T4's 1800 s spectrum; the leader
    # waited on (22 min idle), then started a job only to abort it. Now the
    # request is withdrawn as soon as nobody feeds it.
    inner = StaticPlan([spectrum_target()], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, inner)
    queued = asyncio.Event()
    withdrawn = asyncio.Event()

    async def queued_behind_the_other_enclosure(**frame):
        queued.set()
        try:
            await asyncio.sleep(600)  # the other enclosure's long spectrum
        except asyncio.CancelledError:
            withdrawn.set()
            raise
        raise AssertionError("never handed the spectrograph")

    rig.spec.expose = queued_behind_the_other_enclosure
    await rig.start()
    try:
        await wait_until(queued.is_set, 20, what="expose queued")
        for g in rig.guiders:
            g.fail = "acquisition failed: no star found"
        t0 = asyncio.get_running_loop().time()
        await wait_until(withdrawn.is_set, 10, what="request withdrawn")
        assert asyncio.get_running_loop().time() - t0 < 5.0  # not the 600 s queue wait
        await wait_until(lambda: events(rig, "telescope_error"), 5, what="the spectrum failed")
        assert any(
            "while waiting for the spectrograph" in e.detail["error"]
            for e in events(rig, "telescope_error")
        )
        assert not rig.spec.science()
    finally:
        await rig.stop()


# -- operator holds ---------------------------------------------------------------------


async def test_a_held_member_is_not_waited_for(make_rig, tmp_path):
    inner = StaticPlan([spectrum_target()], ["t1", "t2"])
    plan = OperatorHold(inner, ["t1", "t2"], tmp_path / "control", poll=0.05)
    rig = rv_rig(make_rig, tmp_path, plan, seq=dict(spectrum_ready_timeout=8.0))
    rig.guiders[1].start_delay = 5.0  # t2 is slow, then held while the leader waits
    await rig.start()
    serve = asyncio.create_task(plan.serve())
    try:
        await wait_until(lambda: events(rig, "spectrum_session"), 10, what="session")
        send_command(tmp_path / "control", "pause", ["t2"], operator="obs", reason="FAU")
        t_held = asyncio.get_running_loop().time()
        await wait_until(lambda: rig.spec.science(), 5, what="spectrum started")
        assert asyncio.get_running_loop().time() - t_held < 2.0  # not the 8 s timeout
        [frame] = rig.spec.science()
        assert frame["telescopes"] == ["t1"]
        assert [e.detail["telescope"] for e in events(rig, "spectrum_member_held")] == ["t2"]
    finally:
        serve.cancel()


async def test_the_console_parks_one_telescope_now(make_rig, tmp_path):
    control = tmp_path / "control"
    inner = StaticPlan([{**IMAGE, "exptime": 1.0, "count": 1000}], ["t1", "t2"])
    plan = OperatorHold(inner, ["t1", "t2"], control, poll=0.05, hold_idle=0.3)
    rig = make_rig(telescopes=2, plan=plan, seq=dict(idle_release_after=None))
    await rig.start()
    serve = asyncio.create_task(plan.serve())
    try:
        await wait_until(
            lambda: (
                {e.detail["telescope"] for e in events(rig, "exposure_started")} == {"t1", "t2"}
            ),
            10,
            what="both exposing",
        )
        assert rig.dome.ShutterStatus == 0  # open
        send_command(control, "park", ["t2"], operator="obs", reason="check the mount")
        await wait_until(lambda: events(rig, "operator_parked"), 10, what="t2 parked")
        [p] = events(rig, "operator_parked")
        assert p.detail["telescope"] == "t2" and p.detail["parked"] is True
        assert rig.tels[1].AtPark and not rig.tels[0].AtPark
        # Only the mount moved: the roof is open, the lease held, t1 observing.
        assert rig.dome.ShutterStatus == 0
        closes = [e for e in rig.timeline.entries() if e.what in ("CloseShutter", "close")]
        assert not closes
        n1 = len([e for e in events(rig, "exposure_started") if e.detail["telescope"] == "t1"])
        await asyncio.sleep(1.5)
        assert (
            len([e for e in events(rig, "exposure_started") if e.detail["telescope"] == "t1"]) > n1
        )
        assert rig.tels[1].AtPark  # still held and parked
        # Resume: t2 unparks and observes again.
        send_command(control, "resume", ["t2"], operator="obs", reason="mount fine")
        n2 = len([e for e in events(rig, "exposure_started") if e.detail["telescope"] == "t2"])
        await wait_until(
            lambda: (
                len([e for e in events(rig, "exposure_started") if e.detail["telescope"] == "t2"])
                > n2
            ),
            10,
            what="t2 observing again",
        )
        assert not rig.tels[1].AtPark
        assert plan.holds == {}
    finally:
        serve.cancel()


def _parks(rig, i: int) -> list:
    commands = rig.timeline.commands(device=f"t{i + 1}.telescope", outcome="ok")
    return [c for c in commands if c.what == "Park"]


async def test_the_console_parks_an_unparked_telescope_with_no_generation(make_rig, tmp_path):
    """Night 2026-12-14/15: T1, homed by hand with the roof closed, was left
    at home; the console's ``park`` took it for "parked by the last cleanup"
    and did nothing. With no generation running, ``park`` reads ``AtPark``
    and parks an unparked telescope; a parked one is left alone."""
    control = tmp_path / "control"
    plan = OperatorHold(StaticPlan([], ["t1", "t2"]), ["t1", "t2"], control)
    rig = make_rig(telescopes=2, plan=plan)
    rig.tels[0]._parked = False  # homed by hand: not parked
    send_command(control, "park", ["t1", "t2"], operator="obs", reason="left at home")
    [res] = plan.take_in()
    assert res["park_requested"] == {"t1": True, "t2": True}
    await wait_until(lambda: len(events(rig, "operator_parked")) == 2, 10, what="both checked")
    by = {e.detail["telescope"]: e.detail for e in events(rig, "operator_parked")}
    assert by["t1"]["parked"] and by["t1"]["moved"] and by["t1"]["gen"] is None
    assert by["t2"]["parked"] and not by["t2"]["moved"]
    assert rig.tels[0].AtPark and rig.tels[1].AtPark
    assert len(_parks(rig, 0)) == 1 and _parks(rig, 1) == []  # t2 left alone
    assert rig.dome.opens == 0 and not rig.timeline.commands(device="dome")


async def test_the_console_never_parks_a_telescope_under_manual_control(make_rig):
    class Manual(StaticPlan):
        def manual_session(self, telescope):
            return object() if telescope == "t1" else None

    rig = make_rig(plan=Manual([], ["t1"]))
    rig.tel._parked = False
    assert rig.sequencer.request_park("t1", "x") is False
    await asyncio.sleep(1.0)
    assert _parks(rig, 0) == [] and not rig.tel.AtPark


@pytest.mark.parametrize("hold", ["observing", "pause", "manual"])
async def test_an_unparked_telescope_is_parked_while_the_lease_waits(make_rig, tmp_path, hold):
    """Night 2026-12-14/15: the supervisor refuses every lease while a
    telescope is not parked, and the sequencer only ever parked in a
    generation's cleanup, so a telescope homed by hand kept the roof closed.
    Here t2 is left unparked before the first lease: while the lease waits,
    the sequencer parks it (``observing``: it has light work; ``pause``:
    held by the console, which blocks the lease as much), the lease is
    granted and t1 observes. ``manual``: under an operator's manual control
    it is never parked (and so the lease waits)."""
    control = tmp_path / "control"
    inner = StaticPlan([{**IMAGE, "exptime": 1.0, "count": 1000}], ["t1", "t2"])
    plan = OperatorHold(inner, ["t1", "t2"], control, poll=0.05, hold_idle=0.3)
    rig = make_rig(
        telescopes=2,
        plan=plan,
        weather_safe=False,
        supervise_parking=True,
        seq=dict(lease_wait_recheck=0.5, idle_release_after=None),
    )
    if hold != "observing":
        send_command(control, hold, ["t2"], operator="obs", reason="test")
        plan.take_in()
    await rig.start()
    serve = asyncio.create_task(plan.serve())
    try:
        await wait_until(lambda: events(rig, "lease_waiting"), 10, what="waiting for a lease")
        rig.tels[1]._parked = False  # homed by hand: at home, not parked
        rig.weather.set_safe(True)
        if hold == "manual":
            await asyncio.sleep(10.0)
            assert not events(rig, "park_while_waiting") and _parks(rig, 1) == []
            assert not rig.timeline.events("lease_granted") and rig.dome_closed()
            return
        await wait_until(lambda: rig.cams[0].exposures_started > 0, 30, what="t1 observing")
        [p] = events(rig, "park_while_waiting")
        assert p.detail["telescope"] == "t2" and p.detail["parked"] is True
        [park] = _parks(rig, 1)
        [granted] = rig.timeline.events("lease_granted")
        assert park.t < granted.t and park.source == "seq/park-while-waiting:t2"
        assert rig.dome_open()
        if hold == "pause":
            assert rig.tels[1].AtPark and rig.cams[1].exposures_started == 0
    finally:
        serve.cancel()


# -- a spectrograph marked down during calibrations (MINERVA dry run 2026-12-04) ---------

CAL_FRAMES = [{"kind": "bias", "exptime": 0, "n": 1}, {"kind": "dark", "exptime": 0.1, "n": 1}]


def _starts(rig, target):
    return [e for e in events(rig, "target_start") if e.detail["target"] == target]


async def test_a_calibration_run_ends_when_the_spectrograph_is_marked_down(make_rig, tmp_path):
    """MINERVA dry run 2026-12-04: the morning calibrations' spectrograph
    jobs failed 3 times and the spectrograph was marked down; the calibration
    plan got the observation back (``failed``: re-queued at the front), and
    the sequencer handed it out again at once, refused it ("marked down")
    and so on, every 0.5 ms for two hours, until the kernel killed the
    night. Now the run skips it, takes the rest of the list, and ends."""
    plan = CalibrationPlan(["t1", "t2"], biases=1, spectrograph=CAL_FRAMES)
    rig = health_rig(make_rig, tmp_path, plan, spectrograph_recovery_interval=60.0)
    await run_to_end(rig, timeout=60.0)
    seq = rig.sequencer
    assert seq.spectrograph_down and "2 faults in a row" in seq.spectrograph_down
    # Two tries (the faults that marked it down), then one skip: no spin.
    assert len(_starts(rig, "spectrograph calibration")) == 2
    assert len([c for c in rig.spec.calls if c[0] == "calibrate"]) == 2
    [skip] = events(rig, "spectrograph_skipped")
    assert skip.detail["target"] == "spectrograph calibration"
    assert skip.detail["requeued"] is False
    assert [e.detail["failures"] for e in events(rig, "spectrograph_error")] == [1, 2]
    assert [u[1] for u in plan.unsupported_log] == ["spectrograph calibration"]
    # The telescopes' own darks were still taken; nobody's error.
    assert ("t1", "bias", "complete", 1) in plan.history
    assert ("t2", "bias", "complete", 1) in plan.history
    assert not events(rig, "telescope_error")
    assert all(u.finished and not u.gave_up for u in seq.units.values())


class StubbornPlan(SpecPlan):
    """Told the spectrograph is down, but hands out the same spectrum anyway
    (a plan's bug): the sequencer must not spin on it."""

    n = 0

    def _obs(self):
        return Observation.from_dict(spectrum_target("rv", feed=["t1"], id=f"rv-{self.n}"))

    async def next_observation(self, telescope):
        if telescope != "t1":
            return None
        self.n += 1
        return self._obs()

    async def peek(self, telescope):
        return None if telescope != "t1" else self._obs()


async def test_a_target_handed_out_again_at_once_is_held(make_rig, tmp_path):
    """The target retry guard (sequencer module doc, "A target that fails
    at once"): 3 quick no-frame tries of one target, then a hold of 30 s,
    60 s, 120 s, ... (at most 600 s); never a spin."""
    plan = StubbornPlan()
    rig = health_rig(
        make_rig,
        tmp_path,
        plan,
        spectrograph_recovery_interval=10**6,
        idle_release_after=None,
        **NO_WALL_CLOCK["seq"],
    )
    await rig.start()
    await asyncio.sleep(1800.0)  # virtual
    starts = _starts(rig, "rv")
    skips = events(rig, "spectrograph_skipped")
    holds = events(rig, "target_hold")
    assert rig.sequencer.spectrograph_down is not None
    assert len(starts) < 50, f"{len(starts)} starts in 30 min"
    assert [h.detail["seconds"] for h in holds[:5]] == [30.0, 60.0, 120.0, 240.0, 480.0]
    assert all(h.detail["seconds"] <= 600.0 for h in holds)
    assert all(s.detail["requeued"] is True for s in skips)
    assert len(events(rig, "spectrograph_error")) == 2  # a skip is not another fault
    assert not events(rig, "telescope_error")


async def test_a_frame_resets_the_target_retry_guard(make_rig, tmp_path):
    seq = health_rig(make_rig, tmp_path, SpecPlan()).sequencer
    unit = seq.units["t1"]
    obs = Observation.from_dict(IMAGE)
    for outcome, frames in [("failed", 0), ("interrupted", 0), ("failed", 1), ("failed", 0)]:
        unit.attempt = (obs.name, 0.0)
        seq._report(unit, obs, outcome, [object()] * frames)
    assert unit.hold_until == 0.0 and unit.quick_fails and len(unit.quick_fails) == 1
    other = Observation.from_dict({**IMAGE, "name": "other"})
    for _ in range(2):
        unit.attempt = (other.name, 0.0)
        seq._report(unit, other, "failed", [])
    assert unit.hold_until == 0.0  # another target starts its own count
    unit.attempt = (other.name, 0.0)
    seq._report(unit, other, "failed", [])
    assert unit.hold_until > 0.0 and unit.target_holds == 1
    [hold] = seq.timeline.events("target_hold")
    assert hold.detail["target"] == "other" and hold.detail["seconds"] == 30.0


# -- the restart rung: the spectrograph PC's server (docs/kiwispec.md) ------------------

UNREACHABLE = "stage: KiwiSpecProtocolError: i2stage_get_pos: connection lost: [Errno 104]"


class HungServerSpectrograph(FakeSpectrograph):
    """The KiwiSpec service answers; the spectrograph PC's server behind it
    does not until the restart hook ``revive``s it (MINERVA 2026-12-04)."""

    def __init__(self, timeline) -> None:
        super().__init__(timeline)
        self.hung = True
        self.fail_next = "KiwiSpecProtocolError: led_turn_off: connection lost"
        self.extra: dict = {}

    async def status(self, refresh=False):
        if not self.hung:
            return {"job": None, "busy": None, "alarms": []}
        return {
            "job": None,
            "busy": None,
            "alarms": [UNREACHABLE],
            "server_unreachable": UNREACHABLE,
            **self.extra,
        }

    def revive(self) -> None:
        self.hung, self.fail_next = False, None


def restart_rig(make_rig, tmp_path, plan, *, hook_fails=False, **restart):
    rig = health_rig(make_rig, tmp_path, plan, spectrograph_recovery_interval=60.0)
    rig.spec = rig.sequencer.spectrograph = HungServerSpectrograph(rig.timeline)
    rig.hook_calls = []

    async def hook(spec, timeout):
        rig.hook_calls.append((dict(spec), timeout))
        await asyncio.sleep(50.0)  # the server re-initializes the iodine stage
        if hook_fails:
            raise RuntimeError("restart hook kiwispec-restart exited 1: schtasks: access denied")
        rig.spec.revive()
        return "spectrograph_server listening"

    rig.sequencer.restart_hook = hook
    rig.sequencer.spectrograph_restart = SpectrographRestart(
        {"command": ["kiwispec-restart"]}, **{"settle": 10.0, **restart}
    )
    return rig


async def test_a_hung_spectrograph_server_is_restarted_and_spectra_resume(make_rig, tmp_path):
    """MINERVA 2026-12-03/04: the legacy server hung (every command reset),
    spectra failed, the spectrograph was marked down and only a person could
    bring it back. With a restart hook the recovery check runs it, checks
    again at once, and spectra resume."""
    plan = SpecPlan(spectra=3)
    rig = restart_rig(make_rig, tmp_path, plan)
    plan.imaged = True

    async def idle_then(telescope, inner=plan.next_observation):
        obs = await inner(telescope)
        if obs is None and telescope == "t1" and not plan.available:
            from robofast.plan import Idle

            return Idle(5.0, "waiting for the spectrograph")
        return obs

    plan.next_observation = idle_then
    await rig.start()
    await asyncio.wait_for(asyncio.shield(rig.tasks[-1]), 3600)
    seq = rig.sequencer
    [down] = events(rig, "spectrograph_down")
    [restart] = events(rig, "spectrograph_restart")
    [up] = events(rig, "spectrograph_up")
    assert down.t < restart.t < up.t
    assert restart.detail["ok"] is True and restart.detail["n"] == 1
    assert "listening" in restart.detail["output"]
    assert "Errno 104" in restart.detail["why"]
    assert rig.hook_calls == [({"command": ["kiwispec-restart"]}, 300.0)]
    # Checked again at once (after settle), not a whole interval later.
    checks = [e for e in events(rig, "spectrograph_check") if e.t > restart.t]
    assert checks[0].detail["ok"] and checks[0].t - restart.t < 15.0
    assert up.detail["why"] == "recovery check passed"
    assert [r["object"] for r in seq.spectrum_records] == ["rv0"]
    assert len(seq.spectrograph_restarts) == 1


async def test_no_restart_for_an_alarm_the_server_reports(make_rig, tmp_path):
    rig = restart_rig(make_rig, tmp_path, SpecPlan())
    seq = rig.sequencer
    # A pressure out of range, a failed stage read: replies, not silence.
    st = {"job": None, "busy": None, "alarms": ["stage: KiwiSpecFailed: i2stage_get_pos: fail"]}
    assert await seq._spectrograph_restart(st) is False
    assert await seq._spectrograph_restart({**st, "server_unreachable": None}) is False
    assert rig.hook_calls == [] and not seq.spectrograph_restarts


async def test_no_restart_while_the_spectrograph_is_busy(make_rig, tmp_path):
    rig = restart_rig(make_rig, tmp_path, SpecPlan())
    seq = rig.sequencer
    st = {"alarms": [UNREACHABLE], "server_unreachable": UNREACHABLE}
    running = {"id": 4, "kind": "expose", "state": "running"}
    assert await seq._spectrograph_restart({**st, "job": running, "busy": None}) is False
    assert await seq._spectrograph_restart({**st, "job": None, "busy": "job 5"}) is False
    assert rig.hook_calls == [] and not seq.spectrograph_restarts
    done = {**running, "state": "failed"}
    assert await seq._spectrograph_restart({**st, "job": done, "busy": None}) is True
    assert len(rig.hook_calls) == 1


async def test_restarts_are_bounded_per_night_and_then_escalated(make_rig, tmp_path):
    rig = restart_rig(make_rig, tmp_path, SpecPlan(), max_restarts=2, min_interval=1800.0)
    seq = rig.sequencer
    st = {"job": None, "busy": None, "alarms": [UNREACHABLE], "server_unreachable": UNREACHABLE}
    assert await seq._spectrograph_restart(st) is True
    # Not again within min_interval.
    assert await seq._spectrograph_restart(st) is False
    assert len(rig.hook_calls) == 1
    await asyncio.sleep(1800.0)
    assert await seq._spectrograph_restart(st) is True
    await asyncio.sleep(1800.0)
    # max_restarts used up: escalated once, never run again.
    assert await seq._spectrograph_restart(st) is False
    assert await seq._spectrograph_restart(st) is False
    assert len(rig.hook_calls) == 2
    [ex] = events(rig, "spectrograph_restart_exhausted")
    assert ex.detail["level"] == "critical" and ex.detail["restarts"] == 2


async def test_a_failed_restart_hook_is_an_alarm_and_counts(make_rig, tmp_path):
    rig = restart_rig(make_rig, tmp_path, SpecPlan(), hook_fails=True)
    seq = rig.sequencer
    st = {"job": None, "busy": None, "alarms": [UNREACHABLE], "server_unreachable": UNREACHABLE}
    assert await seq._spectrograph_restart(st) is False
    [r] = events(rig, "spectrograph_restart")
    assert r.detail["ok"] is False and r.detail["level"] == "alarm"
    assert "access denied" in r.detail["error"]
    assert len(seq.spectrograph_restarts) == 1  # counted: max_restarts 1
    assert await seq._spectrograph_restart(st) is False
    assert not events(rig, "spectrograph_restart_exhausted")  # within min_interval
    await asyncio.sleep(1800.0)
    assert await seq._spectrograph_restart(st) is False
    assert len(rig.hook_calls) == 1
    assert events(rig, "spectrograph_restart_exhausted")


async def test_tonights_restarts_are_kept_across_sequencer_runs(make_rig, tmp_path):
    from robofast.night_state import NightState

    rig = restart_rig(make_rig, tmp_path, SpecPlan())
    seq = rig.sequencer
    path = tmp_path / "night-state.json"
    seq.night_state = NightState(path, lambda when: "n20261203", seq.clock)
    st = {"job": None, "busy": None, "alarms": [UNREACHABLE], "server_unreachable": UNREACHABLE}
    assert await seq._spectrograph_restart(st) is True
    # The next run of the night (a restarted sequencer, the morning
    # calibrations) reads it: its one restart tonight is used.
    again = restart_rig(make_rig, tmp_path, SpecPlan())
    nxt = again.sequencer
    nxt.night_state = NightState(path, lambda when: "n20261203", nxt.clock)
    nxt._restore_night()
    assert len(nxt.spectrograph_restarts) == 1
    assert await nxt._spectrograph_restart(st) is False
    assert again.hook_calls == []
    # Another night's file: everything resets.
    other = NightState(path, lambda when: "n20261204", nxt.clock).load()
    assert other.spectrograph_restarts == []


def test_the_restart_config_is_checked():
    r = SpectrographRestart.from_dict(
        {"command": ["/usr/local/lib/robofast/hooks/kiwispec-restart"], "max_restarts": 2}
    )
    assert r.hook == {"command": ["/usr/local/lib/robofast/hooks/kiwispec-restart"]}
    assert (r.timeout, r.settle, r.max_restarts, r.min_interval) == (300.0, 10.0, 2, 1800.0)
    assert SpectrographRestart.from_dict({"url": "http://pc/restart"}).hook == {
        "url": "http://pc/restart"
    }
    for bad in ({}, {"command": "restart.sh"}, {"command": ["x"], "retries": 3}, [1]):
        with pytest.raises(ValueError):
            SpectrographRestart.from_dict(bad)


def test_the_minerva_example_config_has_the_restart_hook():
    import json
    from pathlib import Path

    from robofast.sequencer_service import spectrograph_restart_from_config

    cfg = json.loads((Path(__file__).parents[2] / "sites/minerva/aqawan1.json").read_text())
    r = spectrograph_restart_from_config(cfg)
    assert r is not None and r.max_restarts == 1
    assert r.hook["command"] == ["/usr/local/lib/robofast/hooks/kiwispec-restart"]
    assert spectrograph_restart_from_config({"spectrograph": {"type": "kiwispec"}}) is None
