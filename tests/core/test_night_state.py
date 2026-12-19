"""The night's decisions across the night's sequencer runs (robofast/night_state.py;
docs/recovery.md, "A night is the whole observing night").

MINERVA dry run 2026-11-29: the night is three sequencer processes (evening
calibrations, the night, morning calibrations; deploy/robofast-sequencer@.service
and robofast-calibrations@.service). In the evening calibrations T2's
camera (CCD stuck at 7.5 C, setpoint 5 C) climbed its ladder -- reconnect,
then its one allowed power cycle of the ``inst`` outlet (``max_powercycles``
1) -- and was disabled for the night. The morning calibrations, a new
process, had forgotten all of it: they cooled the camera again, exposed on
it, climbed its ladder again and power-cycled the outlet a second time that
night.

Here each run is a new :class:`~robofast.sequencer.Sequencer` on the same
fakes, sharing the night state file, on a virtual-time loop (the real 900 s
settle time costs nothing), with the site's night rule (America/Phoenix,
rollover at noon): the evening at 16:00 MST and the morning at 06:14 MST
are one night, ``n20261129``.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from robofast import SequencerConfig, Timeline
from robofast.clock import NightRule
from robofast.cooling import CameraCooling, CoolingConfig
from robofast.night_state import NightState
from robofast.plan import CalibrationPlan
from robofast.recovery import DevicePolicy, RecoveryLadder
from robofast.sequencer import Sequencer, TelescopeUnit
from robofast.sequencer_service import night_state_path

from .conftest import FAST_SEQ
from .test_cooling_fault import FakePDU

pytestmark = pytest.mark.virtual_time

RULE = NightRule("America/Phoenix")
#: 16:00 MST, the evening calibrations; 06:14 MST, the morning's: one night.
EVENING = datetime(2026, 11, 29, 23, 0, tzinfo=UTC)
MORNING = datetime(2026, 11, 30, 13, 14, tzinfo=UTC)
#: The next night's evening calibrations.
NEXT_EVENING = datetime(2026, 11, 30, 23, 0, tzinfo=UTC)

#: T2's camera ladder on the dry run (its recovery file's ``camera`` entry).
T2_CAMERA_LADDER = {
    "steps": ["reconnect", "powercycle"],
    "powercycle": {"pdu": "pdu-t2:8000", "switch": 2, "boot_time": 60},
    "step_timeout": 180,
    "verify_timeout": 60,
    "requires_parked": True,
    "camera_warm_above": -5,
    "max_powercycles": 1,
    "min_interval": 1800,
}
#: T2's cooling on the dry run, and its CCD stuck at 7.5 C.
T2_COOLING = {"setpoint": 5.0, "tolerance": 0.75, "settle_timeout": 900}
STUCK = 7.5


def ticking(start: datetime):
    """A clock at ``start`` that runs with (virtual) time."""
    t0 = time.monotonic()
    return lambda: start + timedelta(seconds=time.monotonic() - t0)


def calibrations() -> CalibrationPlan:
    """The calibration plan: biases and 300 s darks on both telescopes."""
    return CalibrationPlan(["t1", "t2"], biases=1, darks=[[300, 5]])


def build_run(rig, when: datetime, path: Path | None, pdu, *, cooling: bool) -> Sequencer:
    """One sequencer run (a new process): t1 is T2 on the dry run (its
    camera ladder, its cooling), t2 a healthy second telescope."""
    units = [
        TelescopeUnit(n, rig.owners[f"{n}.telescope"], rig.owners[f"{n}.camera"])
        for n in ("t1", "t2")
    ]
    u = units[0]
    u.recovery = RecoveryLadder("t1", {"camera": DevicePolicy.from_dict(T2_CAMERA_LADDER)}, pdu=pdu)
    if cooling:
        u.cooling = CameraCooling("t1", CoolingConfig.from_dict(T2_COOLING))
    return Sequencer(
        "seq",
        supervisor=rig.supervisor,
        telescopes=units,
        plan=calibrations(),
        timeline=Timeline(),
        config=SequencerConfig(**FAST_SEQ),
        clock=ticking(when),
        night_rule=RULE,
        night_state=path,
    )


async def run(seq: Sequencer) -> Sequencer:
    await asyncio.wait_for(seq.run(), 30000)
    return seq


def ev(seq: Sequencer, what: str, telescope: str | None = None) -> list:
    return [
        e
        for e in seq.timeline.events(what, "seq")
        if telescope is None or e.detail.get("telescope") == telescope
    ]


def stuck_warm(cam) -> None:
    cam.ambient = cam.coldest = STUCK
    cam.CCDTemperature = STUCK
    cam.CoolerPower = 100.0


async def test_regression_20261130_a_camera_disabled_in_the_evening_stays_disabled_in_the_morning(
    make_rig, tmp_path
):
    """The dry run: the evening calibrations power-cycle t1's camera once
    and disable it for the night. The morning calibrations neither cool it,
    expose on it, climb its ladder nor power-cycle it again; t1 does not
    give up (its darks are unsupported), t2 takes its frames. The next
    night starts afresh: the camera is tried, and power-cycled, again."""
    rig = make_rig(telescopes=2)
    await rig.start(sequencer=False)
    cam = rig.cams[0]
    stuck_warm(cam)
    pdu = FakePDU(cam, fixes=False)
    path = tmp_path / "seq-night-state.json"

    evening = await run(build_run(rig, EVENING, path, pdu, cooling=True))
    u = evening.units["t1"]
    assert u.camera_disabled is not None and "recovery ladder exhausted" in u.camera_disabled
    assert pdu.cycles == [2]  # its one power cycle tonight
    assert ev(evening, "camera_disabled", "t1")
    assert evening.needs_operator  # this run disabled it
    saved = json.loads(path.read_text())
    assert saved["night"] == "n20261129"
    assert saved["telescopes"]["t1"]["camera_disabled"] == u.camera_disabled
    assert len(saved["telescopes"]["t1"]["powercycles"]["camera"]) == 1
    assert saved["telescopes"]["t1"]["incidents"] == 1

    n_exposures, n_cooler = cam.exposures_started, cam.cooler_switched_on
    t2_before = rig.cams[1].exposures_started
    morning = await run(build_run(rig, MORNING, path, pdu, cooling=True))
    m = morning.units["t1"]
    [restored] = ev(morning, "night_state_restored", "t1")
    assert restored.detail["night"] == "n20261129"
    assert restored.detail["camera_disabled"] == u.camera_disabled
    assert restored.detail["powercycles"] == {"camera": 1}
    assert m.camera_disabled == u.camera_disabled
    # Not tried again: no exposure, no cooling, no ladder, no power cycle.
    assert cam.exposures_started == n_exposures
    assert cam.cooler_switched_on == n_cooler
    assert m.cooling is not None and m.cooling.applied_at is None
    assert not ev(morning, "recovery_start") and not ev(morning, "telescope_error", "t1")
    assert pdu.cycles == [2]
    # t1 does not give up over its disabled camera; t2 takes its frames.
    assert not m.gave_up
    assert {e.detail["target"] for e in ev(morning, "observation_unsupported", "t1")} >= {"bias"}
    assert rig.cams[1].exposures_started == t2_before + 6
    assert not morning.needs_operator  # the evening run reported it

    # The next night: everything resets.
    nxt = await run(build_run(rig, NEXT_EVENING, path, pdu, cooling=True))
    assert not ev(nxt, "night_state_restored")
    assert ev(nxt, "recovery_start", "t1")
    assert pdu.cycles == [2, 2]  # power-cycled again: a new night's allowance
    [inc] = [e for e in ev(nxt, "incident", "t1")]
    assert inc.detail["incident"] == "t1-camera-1"
    assert json.loads(path.read_text())["night"] == "n20261130"


class FixingPDU:
    """The PDU server: a cycle of the camera's outlet, recorded; ``fixes``:
    it brings a failed camera back."""

    def __init__(self, cam) -> None:
        self.cam = cam
        self.cycles: list[int] = []
        self.fixes = True

    def __call__(self, address: str) -> FixingPDU:
        return self

    async def off(self, switch: int) -> None:  # off_time: the cycle, as one
        await self.cycle(switch)

    async def on(self, switch: int) -> None:
        pass

    async def cycle(self, switch: int, action: str = "PowerCycle") -> None:
        self.cycles.append(switch)
        if self.fixes:
            self.cam.unfail()


async def test_regression_20261130_the_power_cycle_count_is_per_night_not_per_run(
    make_rig, tmp_path
):
    """max_powercycles 1 a night: the evening run's power cycle brings t1's
    camera back; when it fails again in the morning run, the ladder may not
    cycle it a second time (exhausted: t1 sits out, and the run ends when
    only dark work is left for it). A restart later that night checks t1
    again (still out: no second cycle). The next night may cycle again."""
    rig = make_rig(telescopes=2)
    await rig.start(sequencer=False)
    cam = rig.cams[0]
    pdu = FixingPDU(cam)
    path = tmp_path / "seq-night-state.json"

    cam.fail("Camera Init error")
    evening = await run(build_run(rig, EVENING, path, pdu, cooling=False))
    [done] = ev(evening, "recovery_done", "t1")
    assert done.detail["recovered"] and pdu.cycles == [2]
    assert not evening.units["t1"].gave_up

    cam.fail("Camera Init error")
    morning = await run(build_run(rig, MORNING, path, pdu, cooling=False))
    done = ev(morning, "recovery_done", "t1")[0]
    assert not done.detail["recovered"]
    assert any("already power-cycled 1 time(s) tonight" in t for t in done.detail["tried"])
    assert pdu.cycles == [2]  # not a second time tonight
    m = morning.units["t1"]
    assert m.sitting_out is not None and not m.gave_up and morning.needs_operator
    assert ev(morning, "sitting_out_dark_only")
    [inc] = ev(morning, "incident", "t1")
    assert inc.detail["incident"] == "t1-camera-1"  # the evening's recovered: no incident

    # A restart the same night: t1 is checked again, still out; no second
    # power cycle, no error, no new incident.
    restart = await run(build_run(rig, MORNING + timedelta(minutes=30), path, pdu, cooling=False))
    r = restart.units["t1"]
    assert r.sitting_out is not None and not r.gave_up
    assert ev(restart, "sit_out_check", "t1") and not ev(restart, "telescope_error", "t1")
    assert pdu.cycles == [2] and not ev(restart, "incident", "t1")
    assert not restart.needs_operator
    saved = json.loads(path.read_text())["telescopes"]["t1"]
    assert "recovery ladder exhausted (camera)" in saved["sitting_out"]
    assert saved["gave_up"] is None

    # It is fixed before the next run of the night: that run's check lets it
    # back in, and it takes its frames.
    cam.unfail()
    n = cam.exposures_started
    later = await run(build_run(rig, MORNING + timedelta(minutes=60), path, pdu, cooling=False))
    assert later.units["t1"].sitting_out is None and ev(later, "rejoined", "t1")
    assert cam.exposures_started > n and pdu.cycles == [2]
    assert json.loads(path.read_text())["telescopes"]["t1"]["sitting_out"] is None

    # The next night (failing again): a new allowance.
    cam.fail("Camera Init error")
    nxt = await run(build_run(rig, NEXT_EVENING, path, pdu, cooling=False))
    [done] = ev(nxt, "recovery_done", "t1")
    assert done.detail["recovered"] and pdu.cycles == [2, 2]
    assert not nxt.units["t1"].gave_up


async def test_min_interval_counts_a_cycle_from_an_earlier_run():
    """A power cycle an earlier run made 600 s ago holds ``min_interval``
    (1800 s) in this run too."""
    lad = RecoveryLadder(
        "t1", {"camera": DevicePolicy.from_dict({**T2_CAMERA_LADDER, "max_powercycles": 2})}
    )
    lad.restore_cycles("camera", [600.0])

    async def probe(member):
        return {"AtPark": True, "CameraState": 0, "CCDTemperature": 10.0}[member]

    with pytest.raises(RuntimeError, match=r"power-cycled 60\d s ago"):
        await lad._may_cycle("camera", lad.policies["camera"], probe, None)


def test_the_state_file_of_another_night_is_ignored_and_a_bad_one_moved_aside(tmp_path):
    path = tmp_path / "ns.json"
    clock = ticking(EVENING)
    ns = NightState(path, RULE.name, clock).load()
    assert ns.loaded == "new night" and ns.night == "n20261129"
    ns.telescope("t1").camera_disabled = "dead"
    ns.telescope("t1").powercycles["camera"] = [EVENING]
    ns.save()
    again = NightState(path, RULE.name, ticking(MORNING)).load()
    assert again.loaded == "restored"
    assert again.telescopes["t1"].camera_disabled == "dead"
    assert again.telescopes["t1"].powercycles == {"camera": [EVENING]}
    tomorrow = NightState(path, RULE.name, ticking(NEXT_EVENING)).load()
    assert tomorrow.loaded.startswith("new night") and tomorrow.telescopes == {}
    path.write_text("{not json")
    bad = NightState(path, RULE.name, clock).load()
    assert bad.loaded.startswith("unreadable") and bad.telescopes == {}
    assert not path.exists() and list(tmp_path.glob("ns.json.corrupt-*"))


def test_the_night_state_file_defaults_next_to_the_status_file(tmp_path):
    cfg = {"name": "aqawan1", "status_file": "aqawan1-status.json"}
    assert night_state_path(cfg, tmp_path) == tmp_path / "aqawan1-night-state.json"
    cfg["sequencer_name"] = "aqawan1-sequencer"
    assert night_state_path(cfg, tmp_path) == tmp_path / "aqawan1-sequencer-night-state.json"
    assert night_state_path({**cfg, "night_state": "/var/x.json"}, tmp_path) == Path("/var/x.json")
    assert night_state_path({**cfg, "night_state": False}, tmp_path) is None
    assert night_state_path({"name": "a"}, tmp_path) is None
    with pytest.raises(ValueError, match="night_state"):
        night_state_path({**cfg, "night_state": 3}, tmp_path)
