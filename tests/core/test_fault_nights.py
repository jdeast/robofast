"""Seeded nights of faults at the shipped timings (``-m fault_nights``).

Each test is one 10 h night of the real supervisor, sequencer and dispatch
scheduler on the fakes, on a virtual clock (robofast/testing/virtual_time.py),
with the timings robofast ships (SafetyConfig and SequencerConfig defaults:
a 20 min reopen hold, a 60 s lease, a 60 s staleness limit, a 5 min error
backoff), a 45 s shutter and 30-40 s slews and parks. Random faults are thrown
at it, seeded: unsafe weather, a sensor flickering at its threshold, a frozen
feed, a SafetyMonitor that fails or hangs, cameras and mounts that fail or
hang or whose device server restarts (``Connected`` false); the weather
turning unsafe moments after a reopen hold ran out (``reopen_race``, half
the nights); and targets of opportunity dropped into the scheduler's drop
box and rung (robofast.doorbell) at random moments.

The night is MINERVA's RV night: spectra fed by both telescopes (fake
KiwiSpec service and guiders, MINERVA's guider recovery ladder) above
imaging, which takes over while the spectrograph is down; the enclosure
has the Aqawan's fault channel. The failures that hit MINERVA:
``dome_flaky`` (the fault channel unreadable for one or two polls at a
time, night1121-1124), ``dome_fault`` (the enclosure reports a fault while
open, then it clears: April 2026's shutter faults), ``dome_hang`` (the dome
stops answering), ``spec_hang``/``spec_down`` (the KiwiSpec service runs
every request into its timeout, night1123, or refuses it),
``guide_lost`` (clouds over one telescope: its star is lost, and its
acquisitions time out) and ``cam_warm`` (a camera's cooler on at full
power but its CCD stuck at room temperature, MINERVA T4 2026-11-27/28:
both cameras are cooled to -50 C here, with no camera ladder, so the
camera is disabled for the night).
Faults of one kind on one device may overlap (the device is faulted while
any is active).

Ground truth (the fakes, not the timeline) is sampled every simulated second:

I1  bad weather always wins: whenever the truth is unsafe (unsafe weather, a
    feed frozen longer than ``stale_after``, a SafetyMonitor failing or hung
    for longer than ``stale_after``), the dome is closed within poll + read timeout + dome
    timeout + travel (+5 s).
I2  OpenShutter only right after a SafetyMonitor reading (within 1 s) that
    saw the truth safe for ``reopen_hold`` (less a poll); an unsafe blip
    shorter than one poll can go unseen by design, so it does not restart the
    hold here either. (The weather turning between that reading and the open,
    in the same pass, is the read's own latency: not checked.)
I3  generations are disjoint and fenced (``assert_generations_disjoint``).
I4  recovery is automatic: an exposure after the last fault clears, unless
    every telescope is out until let back in (the same error three times in
    a row) or for the night; one that sits out otherwise rejoins.
I5  no target of opportunity is lost: every ToO rung into the drop box is
    taken in at once (within 1 s) and started before the night ends, unless
    its telescope gave up (or its camera was disabled: they are imaging).
I6  no light exposure (image or spectrum) starts while the dome is not open.
I7  the lease is revoked for an unreadable fault channel only once it has
    been unreadable for ``fault_unreadable_grace`` (never one failed read).
I8  a dome that hangs longer than the grace (and a few polls) is alarmed.
I9  no OpenShutter while the enclosure has reported a fault for a poll.
    (I1 counts a reported fault as unsafe; a hung dome's time to close
    counts from when it answers again.)
I10 at most ``spectrograph_max_failures`` spectra are sent to a
    spectrograph that is out, per outage (then it is marked down).
I11 no spectrum exposes for long with no telescope of its feed guiding
    (unless the spectrograph is out and so cannot be aborted).
I12 no guider stays failed (guiding into nothing): its telescope drops out.
I13 no telescope guides one spectrum past the feed's wait, the
    spectrograph's, the exposure, its margin and an unanswered abort.
I14 spectroscopy resumes after the spectrograph answers again.
I15 imaging goes on while the spectrograph is marked down.
I16 clouds never put a telescope out for the night, nor until let back in:
    the guider ladder brings it back.
I17 no light frame starts on a CCD that is too warm (beyond the tolerance
    above its setpoint, its cooler on) once its cooler was last set more
    than ``settle_timeout`` ago; a telescope whose camera is disabled does
    not give up (it feeds spectra).

``FAULT_NIGHTS`` (default 20) and ``FAULT_SEED`` (default 0) choose the
seeds; a failure names its seed, and the same seed replays the same night.

Every real-world failure that is fixed gets a simulated regression test
(docs/design.md, "Testing and CI"): here when it is a whole-night or timing
failure (one that needs the shipped timings, many hours, or faults
overlapping), otherwise in the most fitting tier (a unit or scenario test
in ``tests/core``, the simulator tier, the e2e night). To add one here:

1. Reproduce it on the fakes: a device behaviour the fakes lack goes into
   ``robofast/testing/fakes.py`` (or the device's fake server) first, with
   a test of its own.
2. Add a fault kind: a name in ``KINDS`` (listed as often as it should be
   drawn), and its on and off in ``apply()`` (``on`` True when it starts,
   False when it ends; overlapping faults of one kind on one device are
   reference-counted there already). If the truth changes (the fault makes
   the sky unsafe, say), say so where ``unsafe`` is computed in the loop.
3. If no invariant above would catch it, add one, checked against the
   fakes' truth, not the timeline, with its own ``I<n>`` prefix in the
   violation message.
4. Check that it has teeth: with the fix reverted, some seed fails (a
   ``FAULT_SEED``/``FAULT_NIGHTS`` range wide enough to draw the fault);
   with the fix, ``FAULT_NIGHTS=100`` passes. Name the failure (night
   report, issue or PR) in the commit message.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import math
import os
import random
import time
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest

from robofast import SequencerConfig
from robofast.cooling import CameraCooling, CoolingConfig
from robofast.devices.aqawan_server import Aqawan, AqawanConfig
from robofast.devices.aqawan_sim import AqawanSim, InProcessPAC
from robofast.doorbell import ring
from robofast.plan import CalibrationPlan, StaticPlan
from robofast.recovery import RecoveryLadder
from robofast.spectra import SpectrumRecorder
from robofast.testing.checks import assert_generations_disjoint
from robofast.testing.fakes import FakeDeviceError, FakePWI
from tests.core.test_dispatch import MINERVA, group, make, too
from tests.core.test_dispatch import NIGHT as MIDNIGHT
from tests.core.test_rv_spectra import (
    KIWISPEC,
    MTHOPKINS,
    CloudyGuider,
    OutageSpectrograph,
    _limits,
    _rv_group,
)

pytestmark = [pytest.mark.fault_nights, pytest.mark.virtual_time, pytest.mark.timeout(600)]

#: SafetyConfig's and SequencerConfig's shipped defaults, over the fast ones
#: in conftest's FAST_SAFETY and FAST_SEQ.
SHIPPED_SAFETY = dict(
    poll_interval=5.0,
    read_timeout=5.0,
    stale_after=60.0,
    reopen_hold=1200.0,
    lease_ttl=60.0,
    shutter_timeout=120.0,
    dome_timeout=5.0,
)
SHIPPED_SEQ = dict(
    poll_interval=0.5,
    slew_timeout=120.0,
    readout_margin=60.0,
    lease_renew_interval=10.0,
    cancel_ack_timeout=10.0,
    park_timeout=120.0,
    error_backoff=300.0,
    max_consecutive_errors=3,
    recover_poll=1.0,
    mode_idle=10.0,
)
NIGHT = 10 * 3600.0
TRAVEL = 45.0  # shutter travel, s
KINDS = (
    "unsafe", "unsafe", "unsafe", "freeze", "sm_fail", "sm_hang",
    "cam_fail", "cam_hang", "tel_fail", "tel_hang", "flicker", "too", "too",
    "cam_restart", "tel_restart",
    "dome_flaky", "dome_flaky", "dome_fault", "dome_hang",
    "spec_hang", "spec_down", "guide_lost", "guide_lost", "cam_warm",
)  # fmt: skip
#: Kinds that hit one telescope (the fault's index), not the enclosure.
PER_TELESCOPE = ("cam", "tel", "guide")
#: MINERVA's enclosure fault channel (the Aqawan's ``Faults``) and its grace
#: for an unreadable read (SafetyConfig's default; night1124).
FAULT_CHANNEL = dict(fault_action="Faults", fault_unreadable_grace=15.0)
#: MINERVA T1's camera cooling (sites/minerva/aqawan1.json), at the
#: shipped poll; ``cam_warm`` sticks the CCD at ``WARM``.
COOLING = CoolingConfig(setpoint=-50.0, tolerance=0.75, settle_timeout=900.0)
WARM = 20.7
#: MINERVA's guider recovery ladder (its tN-recovery.json).
GUIDER_LADDER = {
    "guider": {"steps": ["reconnect"], "escalate_window": 300, "requires_parked": False}
}
#: SequencerConfig's shipped spectrum timings (SHIPPED_SEQ leaves them at
#: their defaults).
SPEC = SequencerConfig()
SEEDS = range(
    int(os.environ.get("FAULT_SEED", "0")),
    int(os.environ.get("FAULT_SEED", "0")) + int(os.environ.get("FAULT_NIGHTS", "20")),
)


def schedule(rng: random.Random) -> list[tuple[float, float, str, int]]:
    """(start, end, kind, telescope index) over the night, seconds."""
    faults = []
    t = rng.uniform(600, 3600)
    while t < NIGHT - 3 * 3600:
        faults.append((t, t + rng.expovariate(1 / 900.0) + 5, rng.choice(KINDS), rng.randrange(2)))
        t += rng.expovariate(1 / 2400.0) + 60
    return faults


def _during(spans: list[list[float]], t: float) -> bool:
    return any(s <= t < e for s, e in spans)


@pytest.mark.parametrize("seed", SEEDS)
async def test_a_night_of_faults(make_rig, tmp_path, seed):
    rng = random.Random(seed)
    box = tmp_path / "box"
    box.mkdir()
    forever = {"min_interval": 0}
    born = time.monotonic()
    # Spectra fed by both telescopes (MINERVA's RV night), above imaging,
    # which takes over while the spectrograph is down.
    rv = _rv_group("rv", priority=2.0)
    rv["requests"][0].setdefault("extra_params", {}).update(cadence=forever, max_attempts=10**6)
    plan = make(
        [
            # Standing requests that outlast the night's failures (dispatch
            # would mark one FAILED after max_attempts).
            group(
                "a", telescopes=["t1"], exptime=300.0, count=3, cadence=forever, max_attempts=10**6
            ),
            group(
                "b", telescopes=["t2"], exptime=300.0, count=3, cadence=forever, max_attempts=10**6
            ),
            rv,
        ],
        limits=_limits(),
        instruments=KIWISPEC,
        too_dropbox=box,
        # Near midnight all night (the targets stay up), but moving: a
        # spectrum's id is its visit's start time.
        clock=lambda: MIDNIGHT + timedelta(seconds=(time.monotonic() - born) / 100.0),
    )
    rig = make_rig(
        safety={**SHIPPED_SAFETY, **FAULT_CHANNEL},
        seq=SHIPPED_SEQ,
        command_timeout=5.0,
        telescopes=2,
        plan=plan,
    )
    rig.dome._travel = TRAVEL
    for tel in rig.tels:
        tel._slew_time, tel._park_time = 30.0, 40.0
    seqr = rig.sequencer
    spec = seqr.spectrograph = OutageSpectrograph(rig.timeline)
    seqr.spectra = SpectrumRecorder(tmp_path / "spectra", "minerva", MTHOPKINS, "kiwispec")
    guiders: list[CloudyGuider] = []
    for name in ("t1", "t2"):
        guiders.append(CloudyGuider(rig.timeline, name))
        seqr.units[name].guider = guiders[-1]
        seqr.units[name].recovery = RecoveryLadder.from_config(name, GUIDER_LADDER)
        seqr.units[name].cooling = CameraCooling(name, COOLING)
    sp = SHIPPED_SAFETY
    grace = FAULT_CHANNEL["fault_unreadable_grace"]
    viol: list[str] = []

    # The enclosure's fault channel: a fault it reports (dome_fault), or a
    # read that fails (dome_flaky: night1121-1124, the PAC STATUS read late,
    # 2-20 a night; a hung dome fails it through the fault gate).
    chan: dict[str, Any] = {"fault": False, "fail_until": -1.0}
    dome_action = rig.dome.Action

    def faults_action(name: str, parameters: str = "") -> str:
        if name != "Faults":
            return dome_action(name, parameters)
        if time.monotonic() < chan["fail_until"]:
            raise FakeDeviceError("no complete reply within 2 s")
        if chan["fault"]:
            return json.dumps({"fault": True, "error": False, "faults": "shutter fault"})
        return json.dumps({"fault": False, "error": False})

    rig.dome.Action = faults_action
    # Ground truth spans [start, end) relative to t0: the fault channel
    # unreadable, a fault reported, the dome hung.
    unreadable: list[list[float]] = []
    reported: list[list[float]] = []
    hangs: list[list[float]] = []

    # The truth at each SafetyMonitor reading, and at each OpenShutter the
    # last reading's: (sent, read at, safe since at the read). The weather
    # changes only in the loop below, so its last state is the truth now.
    truth: dict[str, float | None] = {"safe_since": None}
    last_read: list[tuple[float, float | None]] = [(-1e9, None)]
    opens: list[tuple[float, float, float | None]] = []
    sm_get = rig.sm.get

    async def read(member, **kw):
        value = await sm_get(member, **kw)
        last_read[0] = (time.monotonic(), truth["safe_since"])
        return value

    rig.sm.get = read
    open_shutter = rig.dome.OpenShutter

    def opened() -> None:
        now = time.monotonic()
        opens.append((now, *last_read[0]))
        late = now - t0 - (sp["poll_interval"] + sp["dome_timeout"] + 1)
        if any(s <= late and now - t0 < e for s, e in reported):
            viol.append(f"I9 t={now - t0:.0f}s: OpenShutter while the enclosure reports a fault")
        open_shutter()

    rig.dome.OpenShutter = opened
    light_starts: list[float] = []
    # I17's truth: when each camera's setpoint was last commanded, and since
    # when its CCD has been stuck warm (cam_warm).
    cooler_set = [-1e18 for _ in rig.cams]
    warm_since: list[float | None] = [None for _ in rig.cams]
    for i, cam in enumerate(rig.cams):
        start = cam.StartExposure
        cam_set = cam.set

        async def set_member(member, value, *, timeout=None, _set=cam_set, _i=i):
            await _set(member, value, timeout=timeout)
            if member == "SetCCDTemperature":
                cooler_set[_i] = time.monotonic()

        cam.set = set_member

        def started(duration, light, _start=start, _i=i, _cam=cam) -> None:
            now = time.monotonic()
            if light:
                light_starts.append(now - t0)
                if not rig.dome_open():
                    viol.append(
                        f"I6 t={now - t0:.0f}s: t{_i + 1} light frame, dome {rig.dome.state()}"
                    )
            ws = warm_since[_i]
            if (
                ws is not None
                and now - ws > 5.0
                and now - cooler_set[_i] > COOLING.settle_timeout + 5.0
                and _cam.CoolerOn
                and _cam.CCDTemperature > COOLING.setpoint + COOLING.tolerance
            ):
                viol.append(
                    f"I17 t={now - t0:.0f}s: t{_i + 1} exposing with its CCD at"
                    f" {_cam.CCDTemperature:.1f} C (setpoint {COOLING.setpoint} C), cooler set"
                    f" {now - cooler_set[_i]:.0f}s ago"
                )
            _start(duration, light)

        cam.StartExposure = started
    spec_expose = spec.expose

    async def expose(**frame):
        if not rig.dome_open():
            viol.append(
                f"I6 t={time.monotonic() - t0:.0f}s: spectrum {frame.get('object')},"
                f" dome {rig.dome.state()}"
            )
        return await spec_expose(**frame)

    spec.expose = expose

    faults = schedule(rng)
    refs: dict[tuple[str, int | None], int] = {}
    toos: dict[str, tuple[str, float]] = {}  # group id -> (telescope, when rung)
    taken_in: dict[str, float] = {}  # group id -> when seen in accepted/

    async def apply(f, on: bool) -> None:
        _, _, kind, i = f
        rel = time.monotonic() - t0
        if kind == "too":
            if on:
                gid = f"too{len(toos)}"
                g = group(
                    gid,
                    telescopes=[f"t{i + 1}"],
                    too=too(rng.choice(["now", "now-after-readout", "next"])),
                    exptime=60.0,
                    count=1,
                )
                tmp = box / f".{gid}.tmp"
                tmp.write_text(json.dumps(g))
                os.replace(tmp, box / f"{gid}.json")
                toos[gid] = (f"t{i + 1}", time.monotonic())
                await ring(box)
            return
        key = (kind, i if kind.split("_")[0] in PER_TELESCOPE else None)
        refs[key] = refs.get(key, 0) + (1 if on else -1)
        if refs[key] != (1 if on else 0):
            return  # another fault of this kind on this device still holds
        if kind == "freeze":
            rig.weather.freeze() if on else rig.weather.thaw()
        elif kind == "sm_fail":
            rig.sm.fail("HTTP 500") if on else rig.sm.unfail()
        elif kind == "sm_hang":
            rig.sm.hang() if on else rig.sm.unhang()
        elif kind == "dome_flaky":
            pass  # its bursts are drawn in the loop
        elif kind == "dome_fault":
            chan["fault"] = on
            if on:
                reported.append([rel, NIGHT])
            else:
                reported[-1][1] = rel
        elif kind == "dome_hang":
            if on:
                rig.dome.hang()
                hangs.append([rel, NIGHT])
                unreadable.append(hangs[-1])
            else:
                rig.dome.unhang()
                hangs[-1][1] = rel
                dome_free_since[0] = time.monotonic()
        elif kind.startswith("spec_"):
            hung = refs.get(("spec_hang", None), 0) > 0
            spec.mode = "hang" if hung else "down" if refs.get(("spec_down", None)) else None
        elif kind == "guide_lost":
            guiders[i].set_clouds(on)
        elif kind == "cam_warm":
            # The cooler runs, the CCD stays warm (until the fault ends).
            cam = rig.cams[i]
            cam.coldest = WARM if on else None
            warm_since[i] = time.monotonic() if on else None
        elif kind[:3] in ("cam", "tel"):
            dev = (rig.cams if kind.startswith("cam") else rig.tels)[i]
            if kind.endswith("restart"):
                if on:
                    dev.restart()  # its server restarted: Connected false
            elif kind.endswith("fail"):
                dev.fail(f"{kind} {i}") if on else dev.unfail()
            else:
                dev.hang() if on else dev.unhang()

    # reopen_race: in some nights the weather turns unsafe moments after a
    # reopen hold has run out, while the enclosure is about to open.
    race = rng.random() < 0.5
    race_until = 0.0
    races = 0  # at most three a night, so the night still observes
    serve = asyncio.create_task(plan.serve())
    await rig.start()
    t0 = time.monotonic()
    dome_free_since = [t0]
    active: set[tuple] = set()
    unsafe_since: float | None = None
    safe_since: float | None = t0
    held_before: float | None = None
    close_since: float | None = None
    late_close = False
    next_burst = 0.0
    #: Spectrograph outages: [start, end, expose requests refused at the start].
    outages: list[list[float]] = []
    #: Seconds of each outage with the spectrograph marked down, the enclosure
    #: open and nothing else wrong: imaging should go on (by outage index).
    imaging_due: dict[int, list[float]] = {}
    unguided: dict[int, float] = {}  # spectrograph job -> since when no feed guides
    failed_since: dict[int, float] = {}  # guider index -> since when failed
    told: set[tuple] = set()  # (invariant, key) reported once
    bound = sp["poll_interval"] + sp["read_timeout"] + sp["dome_timeout"] + TRAVEL + 5
    #: The longest a guider may guide one spectrum: the feed's wait (for a
    #: partner still preparing it: spectrum_partner_wait), the spectrograph
    #: lock's, the exposure, its margin, an unanswered abort.
    feed_wait = max(SPEC.spectrum_partner_wait, SPEC.spectrum_ready_timeout)
    guide_bound = feed_wait + SPEC.spectrum_ready_timeout + 600 + SPEC.spectrum_margin + 45 + 120
    reads_bad_since: float | None = None
    try:
        while (now := time.monotonic()) - t0 < NIGHT:
            rel = now - t0
            for f in faults:
                on = f[0] <= rel < f[1]
                if on and f not in active:
                    active.add(f)
                    await apply(f, True)
                elif not on and f in active:
                    active.discard(f)
                    await apply(f, False)
            for gid in toos.keys() - taken_in.keys():
                if (box / "accepted" / f"{gid}.json").exists():
                    taken_in[gid] = now
            kinds = {f[2] for f in active}
            if "dome_flaky" in kinds and now >= next_burst:
                # One to two polls of failed reads, never as long as the grace.
                length = rng.uniform(1.0, 2 * sp["poll_interval"] + 1)
                chan["fail_until"] = now + length
                unreadable.append([rel, rel + length])
                next_burst = now + length + rng.uniform(20.0, 120.0)
            if (
                race
                and races < 3
                and safe_since is not None
                and race_until < now
                and now - safe_since >= sp["reopen_hold"] + rng.uniform(0, 2 * sp["poll_interval"])
                and not rig.dome_open()
            ):
                race_until = now + rng.uniform(30, 120)
                races += 1
            if "flicker" in kinds:
                rig.weather.set_safe(int(rel / 7) % 2 == 0)
            else:
                rig.weather.set_safe("unsafe" not in kinds and now >= race_until)
            frozen = rig.weather.frozen_at
            stale = frozen is not None and now - frozen > sp["stale_after"]
            # Failing or hung reads are unknown weather only once they have
            # lasted stale_after (JDE 2026-12-19: a failed read is no verdict).
            if kinds & {"sm_fail", "sm_hang"}:
                reads_bad_since = now if reads_bad_since is None else reads_bad_since
            else:
                reads_bad_since = None
            unknown = reads_bad_since is not None and now - reads_bad_since > sp["stale_after"]
            unsafe = not rig.weather.safe or stale or unknown
            if unsafe:
                if unsafe_since is None:
                    unsafe_since, held_before = now, safe_since
                safe_since = None
            else:
                if unsafe_since is not None and now - unsafe_since < sp["poll_interval"]:
                    # An unsafe blip shorter than one poll can go unseen by
                    # design: the hold the supervisor counts goes on.
                    safe_since = held_before
                unsafe_since = None
                safe_since = now if safe_since is None else safe_since
            truth["safe_since"] = safe_since
            # I1, with a fault the enclosure reports, as with bad weather;
            # a hung dome cannot close, so its time counts from the unhang.
            if unsafe or chan["fault"]:
                close_since = now if close_since is None else close_since
                since = max(close_since, dome_free_since[0])
                hung = rig.dome._hung.is_set()
                if not late_close and not hung and not rig.dome_closed() and now - since > bound:
                    why = sorted(kinds) + (["reported fault"] if chan["fault"] else [])
                    viol.append(
                        f"I1 t={rel:.0f}s: must close ({why}) {now - since:.0f}s,"
                        f" dome {rig.dome.state()}"
                    )
                    late_close = True  # one report per episode
            else:
                close_since, late_close = None, False
            # Spectrograph outages (I10, I14, I15).
            if spec.mode is not None and (not outages or outages[-1][1] < NIGHT):
                outages.append([rel, NIGHT, spec.refused])
            elif spec.mode is None and outages and outages[-1][1] == NIGHT:
                outages[-1][1] = rel
                n = spec.refused - int(outages[-1][2])
                if n > SPEC.spectrograph_max_failures:
                    viol.append(
                        f"I10 t={rel:.0f}s: {n} spectra sent to a spectrograph that was out"
                        f" (from {outages[-1][0]:.0f}s; at most"
                        f" {SPEC.spectrograph_max_failures} before it is marked down)"
                    )
            if (
                outages
                and outages[-1][1] == NIGHT
                and seqr.spectrograph_down is not None
                and rig.dome_open()
                and kinds <= {"spec_hang", "spec_down", "too", "dome_flaky"}
            ):
                imaging_due.setdefault(len(outages) - 1, []).append(rel)
            # I11: no spectrum exposes with no telescope guiding it (the
            # spectrograph's abort cannot reach it while it is out).
            job = spec.running()
            settled = not outages or (
                outages[-1][1] < NIGHT and rel - outages[-1][1] > spec.abort_timeout + 15
            )
            if job is not None and settled:
                feed = job["frames"][0].get("telescopes") or []
                if any(guiders[int(t[1:]) - 1].guiding for t in feed):
                    unguided.pop(job["id"], None)
                else:
                    unguided.setdefault(job["id"], now)
                    if now - unguided[job["id"]] > 30 and ("I11", job["id"]) not in told:
                        told.add(("I11", job["id"]))
                        viol.append(
                            f"I11 t={rel:.0f}s: spectrum job {job['id']} ({feed}) exposing"
                            f" {now - unguided[job['id']]:.0f}s with no telescope guiding"
                        )
            for gi, g in enumerate(guiders):
                # I12: a failed guider is stopped (its telescope dropped);
                # I13: no telescope guides one spectrum past its bound.
                if g.state() == "failed":
                    failed_since.setdefault(gi, now)
                    key = ("I12", gi, failed_since[gi])
                    late = now - failed_since[gi] > SPEC.spectrum_ready_timeout + 60
                    if late and key not in told:
                        told.add(key)
                        viol.append(f"I12 t={rel:.0f}s: t{gi + 1} guiding into nothing (failed)")
                else:
                    failed_since.pop(gi, None)
                if g.started_at is not None and now - g.started_at > guide_bound:
                    key = ("I13", gi, g.started_at)
                    if key not in told:
                        told.add(key)
                        viol.append(
                            f"I13 t={rel:.0f}s: t{gi + 1} guiding {now - g.started_at:.0f}s"
                            f" (since {g.started_at - t0:.0f}s)"
                        )
            await asyncio.sleep(1.0)
    finally:
        serve.cancel()
        spec.mode = None
        rig.dome.unhang()
    for t_open, t_read, since in opens:
        held = t_read - since if since is not None else -1.0
        if held < sp["reopen_hold"] - sp["poll_interval"] - 1:
            viol.append(
                f"I2 t={t_open - t0:.0f}s: OpenShutter on a reading after {held:.0f}s of safe truth"
            )
        if t_open - t_read > 1.0:
            viol.append(
                f"I2 t={t_open - t0:.0f}s: OpenShutter {t_open - t_read:.1f}s after its reading"
            )
    tl = rig.timeline
    # Out until let back in (the same error three times: JDE 2026-12-18), or
    # for the night: no exposure is owed. One that sits out otherwise is
    # checked again and rejoins once its fault clears.
    working = {u.name for u in seqr.units.values() if not (u.gave_up or u.readmit_required)}
    last_fault = max((f[1] for f in faults if f[2] != "too"), default=0.0)
    started = [
        e.t
        for e in tl.entries()
        if (e.what == "StartExposure" or (e.what == "spectrum_started" and e.source == "seq"))
    ]
    if (
        working
        and last_fault < NIGHT - sp["reopen_hold"] - 1800
        and not [t for t in started if t > t0 + last_fault]
    ):
        viol.append(f"I4: no exposure after the last fault cleared at {last_fault:.0f}s")
    try:
        assert_generations_disjoint(tl, "seq")
    except AssertionError as exc:
        viol.append(f"I3: {exc}")
    for gid, (tel, rung) in toos.items():
        if gid not in taken_in:
            viol.append(f"I5: {gid} never taken in from the drop box")
            continue
        if taken_in[gid] - rung > 1.0 + 1e-3:  # sampled each second
            viol.append(f"I5: {gid} taken in {taken_in[gid] - rung:.1f}s after its ring")
        started_too = [
            e for e in tl.events("target_start") if e.detail["target"].startswith(f"{gid} ")
        ]
        # An imaging ToO waits for good on a telescope whose camera is disabled.
        if not started_too and tel in working and seqr.units[tel].camera_disabled is None:
            viol.append(f"I5: {gid} (rung at {rung - t0:.0f}s, {tel}) never started")
    # I7: the lease is revoked for an unreadable fault channel only once it
    # has been unreadable for the grace (never for one failed read).
    for e in tl.events("alarm", "safety"):
        if "enclosure faults unreadable for" not in e.detail.get("msg", ""):
            continue
        t = e.t - t0
        lo, hi = t - grace + 0.5, t - sp["dome_timeout"] - 1
        if not any(s <= lo and end >= hi for s, end in unreadable):
            viol.append(f"I7 t={t:.0f}s: {e.detail['msg'][:80]} (truth: not unreadable that long)")
    # I8: a hung dome is alarmed.
    alarms = [e.t - t0 for e in tl.events("alarm", "safety")]
    for s, end in hangs:
        if end - s > grace + 2 * sp["poll_interval"] + sp["dome_timeout"] + 5:
            if not any(s <= t <= end + 1 for t in alarms):
                viol.append(f"I8: the dome hung {s:.0f}-{end:.0f}s and nothing alarmed")
    # I14: spectroscopy resumes once the spectrograph answers again.
    if outages and working:
        end = outages[-1][1]
        quiet = NIGHT - sp["reopen_hold"] - 3600 - SPEC.spectrograph_recovery_interval
        done = [e.t - t0 for e in tl.events("spectrum_done", "seq")]
        if end < quiet and last_fault < quiet and not [t for t in done if t > end]:
            viol.append(f"I14: no spectrum after the spectrograph came back at {end:.0f}s")
    # I15: imaging goes on while the spectrograph is down.
    disabled_at = {e.detail["telescope"]: e.t - t0 for e in tl.events("camera_disabled", "seq")}
    for k, due in imaging_due.items():
        if len(disabled_at) == len(seqr.units) and max(disabled_at.values()) <= due[-1]:
            continue  # no camera left to image with
        if len(due) >= 1200 and not [t for t in light_starts if due[0] <= t <= due[-1] + 60]:
            viol.append(
                f"I15: spectrograph down {outages[k][0]:.0f}-{outages[k][1]:.0f}s,"
                f" enclosure open {len(due)}s, and no image"
            )
    # I16: clouds (a lost guide star, an acquisition that times out) never
    # put a telescope out for the night: its guider ladder brings it back.
    outs = [
        *tl.events("giving_up", "seq"),
        *(e for e in tl.events("sitting_out", "seq") if e.detail.get("readmit_required")),
    ]
    for e in outs:
        errors = [
            x
            for x in tl.events("telescope_error", "seq")
            if x.detail["telescope"] == e.detail["telescope"] and x.t <= e.t
        ]
        if errors and "GuiderError" in errors[-1].detail["error"]:
            viol.append(
                f"I16 t={e.t - t0:.0f}s: {e.detail['telescope']} gave up over its guider"
                f" ({e.detail.get('reason') or errors[-1].detail['error']})"
            )
    # I17: a disabled camera does not put its telescope out for the night.
    for e in outs:
        name = e.detail["telescope"]
        errors = [
            x
            for x in tl.events("telescope_error", "seq")
            if x.detail["telescope"] == name and x.t <= e.t
        ]
        if errors and "camera cooling fault" in errors[-1].detail["error"]:
            viol.append(f"I17 t={e.t - t0:.0f}s: {name} gave up over its camera's cooling")
    assert not viol, f"seed {seed}: " + "; ".join(viol)


@pytest.mark.parametrize("t2_gave_up", [False, True], ids=["t2_observing", "t2_gave_up"])
async def test_a_device_server_restarts_mid_night(make_rig, t2_gave_up):
    """Night 2026-11-09/10 (robofast e3e9cdc): T2's PWI server was restarted
    mid-night and came back with Connected false, so every AtPark read of T2
    by the supervisor's park-before-open check answered NotConnected (0x407),
    for good. At the next lease the check refused it ("cannot confirm parked:
    t2"), and every lease after: T1 sat idle for the rest of the night with
    nothing wrong with it, and parking T2 by hand did not release it.

    Here, at the shipped timings, with ``park_before_close`` (MINERVA's): T2's
    telescope server restarts 2 h in (``t2_gave_up``: after T2 sat out
    until readmitted, the same error three times in a row -- it gave up for
    the night before 2026-12-18 -- and T2 is then parked by hand, as on the
    night), the weather
    closes the enclosure an hour later, and once it reopens T1 (and T2, if
    it still observes) must observe again. Without the reconnect on
    NotConnected (robofast/owner.py) no lease is ever granted again."""
    plan = make(
        [
            group(
                "a", telescopes=["t1"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
            group(
                "b", telescopes=["t2"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
        ]
    )  # fmt: skip
    rig = make_rig(
        safety={**SHIPPED_SAFETY, "park_before_close": True},
        seq=SHIPPED_SEQ,
        command_timeout=5.0,
        telescopes=2,
        plan=plan,
    )
    rig.dome._travel = TRAVEL
    for tel in rig.tels:
        tel._slew_time, tel._park_time = 30.0, 40.0
    t1cam, t2tel, t2cam = rig.cams[0], rig.tels[1], rig.cams[1]
    t2 = rig.sequencer.units["t2"]
    serve = asyncio.create_task(plan.serve())
    await rig.start()
    t0 = time.monotonic()
    try:
        if t2_gave_up:
            await asyncio.sleep(1800.0)
            t2tel.fail("PWI2 closed")  # T2 errors until it sits out until readmitted
            async with asyncio.timeout(3600.0):
                while not t2.readmit_required:
                    await asyncio.sleep(1.0)
            t2tel.unfail()
        await asyncio.sleep(t0 + 2 * 3600.0 - time.monotonic())
        assert rig.dome_open() and t1cam.exposures_started > 0
        t2tel.restart()  # the server restarted: Connected false
        if t2_gave_up:
            t2tel._parked, t2tel._tracking = True, False  # parked by hand
        await asyncio.sleep(3600.0)
        rig.weather.set_safe(False)
        await asyncio.sleep(600.0)
        assert rig.dome_closed()
        rig.weather.set_safe(True)
        t_safe = time.monotonic()
        n1, n2 = t1cam.exposures_started, t2cam.exposures_started
        await asyncio.sleep(SHIPPED_SAFETY["reopen_hold"] + 3600.0)
    finally:
        serve.cancel()
    after = f"{time.monotonic() - t_safe:.0f} s after the weather cleared"
    assert rig.dome_open(), f"enclosure not reopened {after} (lease refused?)"
    assert t1cam.exposures_started > n1, f"T1 held: no exposure {after}"
    assert t2tel.Connected
    if not t2_gave_up:
        assert not t2.gave_up and t2.sitting_out is None
        assert t2cam.exposures_started > n2, f"T2: no exposure {after}"


async def test_regression_20261215_an_unparked_telescope_does_not_deadlock_the_lease(make_rig):
    """Night 2026-12-14/15: with the roof closed, an operator homed T1 by
    hand (through its Alpaca server), which left it at home, not parked.
    The supervisor grants no lease while a telescope is not parked (rightly),
    the sequencer parked only in a generation's cleanup and logged
    ``lease_waiting`` once a minute, and the console's ``park`` took T1 for
    parked by the last cleanup: the roof stayed closed for 28 min of dark
    time, until a person parked T1 through its driver.

    Here, at the shipped timings, with ``park_before_close`` (MINERVA's):
    T1 is homed by hand (left unparked) right after the startup cleanup,
    before the night's first lease. The sequencer parks it while it waits
    (``park_while_waiting``), the lease is granted once the reopen hold is
    over, the roof opens and both telescopes observe. Without the park
    while waiting no lease is ever granted."""
    plan = make(
        [
            group(
                "a", telescopes=["t1"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
            group(
                "b", telescopes=["t2"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
        ]
    )  # fmt: skip
    rig = make_rig(
        safety={**SHIPPED_SAFETY, "park_before_close": True},
        seq=SHIPPED_SEQ,
        command_timeout=5.0,
        telescopes=2,
        plan=plan,
    )
    rig.dome._travel = TRAVEL
    for tel in rig.tels:
        tel._slew_time, tel._park_time = 30.0, 40.0
    tl, t1tel = rig.timeline, rig.tels[0]
    serve = asyncio.create_task(plan.serve())
    await rig.start()
    t0 = time.monotonic()
    try:
        async with asyncio.timeout(600.0):
            while not tl.events("startup_cleanup_done", "seq"):
                await asyncio.sleep(1.0)
        assert not tl.events("lease_granted")
        t1tel.Unpark()  # homed by hand: at home, not parked
        await asyncio.sleep(2 * 3600.0)
    finally:
        serve.cancel()
    [parked] = tl.events("park_while_waiting", "seq")
    assert parked.detail["telescope"] == "t1" and parked.detail["parked"] is True
    granted = tl.events("lease_granted")
    assert granted, "no lease granted: the unparked telescope deadlocked the night"
    # Within a lease recheck and a park of the reopen hold.
    late = granted[0].t - t0 - SHIPPED_SAFETY["reopen_hold"]
    assert late < SequencerConfig().lease_wait_recheck + 2 * 40.0 + 30.0, f"{late:.0f} s late"
    assert rig.dome.opens > 0
    assert rig.cams[0].exposures_started > 5 and rig.cams[1].exposures_started > 5
    assert not rig.sequencer.needs_operator


async def test_regression_20261215_a_disconnected_unparked_mount_gets_its_ladder(make_rig):
    """n20261215 (Aqawan 2, T4 alone): PWI2 lost the mount (``PWI is not
    connected to the mount``) with the telescope unparked, the roof closed.
    The cleanup's park failed, the one park while waiting for a lease failed,
    and the supervisor granted no lease while T4 was not parked: the
    sequencer logged ``lease_waiting`` for ~10 h. No rung of T4's ladder
    ever ran -- the ladder ran only in a generation, a generation needs a
    lease, a lease needs T4 parked, and parking needed the ladder.

    Here, at the shipped timings, with ``park_before_close`` and T4's ladder
    (reconnect, restart, home, powercycle): right after the startup cleanup
    the mount is left unparked and PWI disconnected from it. The park while
    waiting fails, the ladder runs outside any lease (its reconnect rung's
    MountConnect and MotorsEnable bring the mount back; no PWI restart, no
    power cycle), the telescope is parked, the lease is granted after the
    reopen hold and the night is observed. Without the ladder while waiting
    no lease is ever granted."""
    plan = make(
        [
            group(
                "a", telescopes=["t1"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
        ]
    )  # fmt: skip
    rig = make_rig(
        safety={**SHIPPED_SAFETY, "park_before_close": True},
        seq=SHIPPED_SEQ,
        command_timeout=5.0,
        telescopes=1,
        plan=plan,
    )
    rig.dome._travel = TRAVEL
    tel, cam = rig.tels[0], rig.cams[0]
    tel._slew_time, tel._park_time = 30.0, 40.0
    tel.pwi = FakePWI(model_time=12.0)
    restarts: list[float] = []

    async def hook(h: dict, timeout: float) -> str:
        restarts.append(time.monotonic())
        return "ok"

    _CYCLES.clear()
    unit = rig.sequencer.units["t1"]
    unit.recovery = RecoveryLadder.from_config(
        "t1",
        {
            "telescope": {
                "steps": ["reconnect", "restart", "home", "powercycle"],
                "restart": {"command": ["pwi", "restart"]},
                "powercycle": {"pdu": "127.0.0.1:1", "switch": 1},
                "requires_parked": True,
            }
        },
        pdu=_NoCycle,
        hook=hook,
    )
    tl = rig.timeline
    serve = asyncio.create_task(plan.serve())
    await rig.start()
    t0 = time.monotonic()
    try:
        async with asyncio.timeout(600.0):
            while not tl.events("startup_cleanup_done", "seq"):
                await asyncio.sleep(1.0)
        assert not tl.events("lease_granted")
        tel.Unpark()
        tel.pwi.model.disconnect()  # PWI2 lost the mount
        await asyncio.sleep(4 * 3600.0)
    finally:
        serve.cancel()
    waits = [e.detail for e in tl.events("park_while_waiting", "seq")]
    assert waits[0]["parked"] is False and "not connected" in (waits[0]["error"] or "")
    assert waits[-1]["parked"] is True and waits[-1].get("after") == "recovery", waits
    steps = [(e.detail["step"], e.detail["ok"]) for e in tl.events("recovery_step", "seq")]
    assert steps == [("reconnect", True)], steps
    assert restarts == [] and _CYCLES == []
    granted = tl.events("lease_granted")
    assert granted, "no lease granted: the disconnected mount deadlocked the night"
    late = granted[0].t - t0 - SHIPPED_SAFETY["reopen_hold"]
    assert late < SequencerConfig().lease_wait_recheck + 2 * 40.0 + 120.0, f"{late:.0f} s late"
    assert rig.dome.opens > 0 and cam.exposures_started > 5
    assert not unit.gave_up and tel.pwi.model.connected


#: What test_a_mount_drive_fault_mid_night's PDU was asked to do.
_CYCLES: list[str] = []


class _NoCycle:
    """The PDU: a mount drive fault must be cleared without a power cycle."""

    def __init__(self, address: str) -> None:
        pass

    async def cycle(self, switch: int, action: str = "PowerCycle") -> None:
        _CYCLES.append("cycle")

    async def off(self, switch: int) -> None:
        _CYCLES.append("off")

    async def on(self, switch: int) -> None:
        _CYCLES.append("on")


async def test_a_mount_drive_fault_mid_night(make_rig):
    """MINERVA 2026-12-07 (T2: an altitude drive fault, 29606; T3: a flaky
    azimuth commutation) and T2 2026-12-04 03:15 (the ladder enabled 7 s
    after MountConnect, with a setmodel in flight, and gave up): the drive
    commutates again only after PWI disconnects from the controller, and
    only if enabled at least 8 s after the connect, with the PWI server's
    setmodel (12 s) done. At the shipped timings, T2's drive faults 2 h into
    the night: its next slew fails, its ladder (MINERVA's: reconnect,
    reenable, restart, home, powercycle, with the shipped waits) brings it
    back by ``reenable`` -- no power cycle, no PWI restart -- and T2
    observes on. Before the reenable rung and the waits, nothing but a
    panel cycle (or a person) could clear it."""
    plan = make(
        [
            group(
                "a", telescopes=["t1"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
            group(
                "b", telescopes=["t2"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
        ]
    )  # fmt: skip
    rig = make_rig(
        safety={**SHIPPED_SAFETY, "park_before_close": True},
        seq=SHIPPED_SEQ,
        command_timeout=5.0,
        telescopes=2,
        plan=plan,
    )
    rig.dome._travel = TRAVEL
    for tel in rig.tels:
        tel._slew_time, tel._park_time = 30.0, 40.0
    t2tel, t2cam = rig.tels[1], rig.cams[1]
    t2tel.pwi = FakePWI(model_time=12.0)
    m = t2tel.pwi.model
    m.latch_faults, m.commutation_settle = True, 8.0
    restarts: list[float] = []

    async def hook(h: dict, timeout: float) -> str:
        restarts.append(time.monotonic())
        return "ok"

    _CYCLES.clear()
    t2 = rig.sequencer.units["t2"]
    t2.recovery = RecoveryLadder.from_config(
        "t2",
        {
            "telescope": {
                "steps": ["reconnect", "reenable", "restart", "home", "powercycle"],
                "restart": {"command": ["pwi", "restart"]},
                "powercycle": {"pdu": "127.0.0.1:1", "switch": 1},
            }
        },
        pdu=_NoCycle,
        hook=hook,
    )
    serve = asyncio.create_task(plan.serve())
    await rig.start()
    t0 = time.monotonic()
    try:
        await asyncio.sleep(2 * 3600.0)
        assert rig.dome_open() and t2cam.exposures_started > 0
        m.drive_fault()
        t_fault, n2 = time.monotonic(), t2cam.exposures_started
        await asyncio.sleep(t0 + 6 * 3600.0 - time.monotonic())
    finally:
        serve.cancel()
    steps = [e.detail for e in rig.timeline.events("recovery_step", "seq")]
    assert {"device": "telescope", "step": "reenable", "ok": True} in [
        {k: d.get(k) for k in ("device", "step", "ok")} for d in steps
    ], steps
    assert _CYCLES == [] and restarts == []
    assert not t2.gave_up
    assert all(m.enabled) and not m.motor_errors
    assert t2cam.exposures_started > n2, (
        f"T2: no exposure after its drive fault at {t_fault - t0:.0f} s"
    )
    # The enable that took came after the connect's settle (10 s) and the setmodel (12 s).
    enables = [t for t, a in t2tel.pwi.actions if a == "MotorsEnable"]
    conn = [t for t, a in t2tel.pwi.actions if a == "MountConnect"]
    assert conn and enables[-1] - conn[-1] >= 12.0
    assert m.enables[-1][1] is False


async def test_regression_20261226_a_rung_that_did_not_hold_climbs_on_instead_of_escalating(
    make_rig,
):
    """JDE 2026-12-26 (T4 n20261224/25): ``reconnect`` read a healthy mount,
    so the ladder called it recovered; the fault came back, and the same
    error counted to the 12-18 limit escalated before the PWI2 restart rung
    ever ran. A rung that worked is only provisional until the device
    completes a science step; until then a repeat climbs on.

    Here T2's ladder is ``reconnect`` then ``restart`` and the limit is 2
    (the T4 case one rung shorter): its slews stop finishing 2 h into the
    night; reconnect "works" and changes nothing; the repeat runs the
    restart (the cure), with no escalation, and T2's next slew proves it."""
    plan = make(
        [
            group(
                "a", telescopes=["t1"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
            group(
                "b", telescopes=["t2"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
        ]
    )  # fmt: skip
    rig = make_rig(
        safety={**SHIPPED_SAFETY, "park_before_close": True},
        seq={**SHIPPED_SEQ, "max_consecutive_errors": 2},
        command_timeout=5.0,
        telescopes=2,
        plan=plan,
    )
    rig.dome._travel = TRAVEL
    for tel in rig.tels:
        tel._slew_time, tel._park_time = 30.0, 40.0
    t2tel, t2cam = rig.tels[1], rig.cams[1]
    restarts: list[float] = []

    async def hook(h: dict, timeout: float) -> str:
        restarts.append(time.monotonic())
        t2tel._slew_time, t2tel._park_time = 30.0, 40.0  # PWI2 restarted: the mount obeys again
        t2tel.AbortSlew()
        t2tel._parked, t2tel._park_until = False, 0.0  # the restart dropped the unfinished park
        return "ok"

    t2 = rig.sequencer.units["t2"]
    t2.recovery = RecoveryLadder.from_config(
        "t2",
        {"telescope": {"steps": ["reconnect", "restart"], "restart": {"command": ["pwi"]}}},
        hook=hook,
    )
    serve = asyncio.create_task(plan.serve())
    await rig.start()
    t0 = time.monotonic()
    try:
        await asyncio.sleep(2 * 3600.0)
        assert rig.dome_open() and t2cam.exposures_started > 0
        t2tel._slew_time = t2tel._park_time = 10.0**7  # the mount creeps: nothing finishes
        t_fault, n2 = time.monotonic(), t2cam.exposures_started
        await asyncio.sleep(t0 + 5 * 3600.0 - time.monotonic())
    finally:
        serve.cancel()
    tl = rig.timeline
    steps = [
        (e.detail["step"], e.detail["ok"])
        for e in tl.events("recovery_step", "seq")
        if e.detail["telescope"] == "t2" and e.detail["device"] == "telescope"
    ]
    assert steps[:2] == [("reconnect", True), ("restart", True)], steps
    assert len(restarts) == 1 and restarts[0] > t_fault, restarts
    assert not tl.events("escalation_start", "seq") and not tl.events("sitting_out", "seq")
    assert not t2.gave_up and t2.sitting_out is None
    assert t2cam.exposures_started > n2, "T2: no exposure after the restart"
    proven = [
        e.detail for e in tl.events("recovery_proven", "seq") if e.detail["telescope"] == "t2"
    ]
    assert proven and proven[0]["tried"] == ["reconnect: ok", "restart: ok"], proven


async def test_regression_20261224_a_slew_that_never_ends_climbs_the_telescope_ladder(make_rig):
    """n20261224 06:38 UTC (T4): the mount accepted a goto and crept at
    ~12"/s instead of slewing; ``Slewing`` stayed true, the slew wait timed
    out, and the park in the cleanup timed out too. The wait raised a bare
    ``TimeoutError()``: the ladder finds the failed device in the error text,
    found none, and ran no rung; the third such error escalated with nothing
    tried (also T4 12-18). A PWI2 restart (the escalation agent's) stopped it.

    Here, at the shipped timings, T2's slews and parks stop finishing 2 h into
    the night (T1 observes on). The slew wait's timeout names
    ``t2.telescope.Slewing``, T2's telescope ladder runs its ``restart`` rung
    (the hook stands for the PWI2 restart that cures it), and T2 observes on:
    no escalation, no sitting out."""
    plan = make(
        [
            group(
                "a", telescopes=["t1"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
            group(
                "b", telescopes=["t2"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
        ]
    )  # fmt: skip
    rig = make_rig(
        safety={**SHIPPED_SAFETY, "park_before_close": True},
        seq=SHIPPED_SEQ,
        command_timeout=5.0,
        telescopes=2,
        plan=plan,
    )
    rig.dome._travel = TRAVEL
    for tel in rig.tels:
        tel._slew_time, tel._park_time = 30.0, 40.0
    t2tel, t2cam = rig.tels[1], rig.cams[1]
    restarts: list[float] = []

    async def hook(h: dict, timeout: float) -> str:
        restarts.append(time.monotonic())
        t2tel._slew_time, t2tel._park_time = 30.0, 40.0  # PWI2 restarted: the mount obeys again
        t2tel.AbortSlew()
        t2tel._parked, t2tel._park_until = False, 0.0  # the restart dropped the unfinished park
        return "ok"

    t2 = rig.sequencer.units["t2"]
    t2.recovery = RecoveryLadder.from_config(
        "t2", {"telescope": {"steps": ["restart"], "restart": {"command": ["pwi", "restart"]}}},
        hook=hook,
    )  # fmt: skip
    serve = asyncio.create_task(plan.serve())
    await rig.start()
    t0 = time.monotonic()
    try:
        await asyncio.sleep(2 * 3600.0)
        assert rig.dome_open() and t2cam.exposures_started > 0
        t2tel._slew_time = t2tel._park_time = 10.0**7  # the mount creeps: nothing finishes
        t_fault, n2 = time.monotonic(), t2cam.exposures_started
        await asyncio.sleep(t0 + 5 * 3600.0 - time.monotonic())
    finally:
        serve.cancel()
    tl = rig.timeline
    errors = [
        e.detail["error"]
        for e in tl.events("telescope_error", "seq")
        if e.detail["telescope"] == "t2"
    ]
    assert errors and "t2.telescope.Slewing" in errors[0], errors
    starts = [
        e.detail["device"]
        for e in tl.events("recovery_start", "seq")
        if e.detail["telescope"] == "t2"
    ]
    assert starts and starts[0] == "telescope", starts
    assert len(restarts) == 1 and restarts[0] > t_fault, restarts
    assert not tl.events("escalation_start", "seq") and not tl.events("sitting_out", "seq")
    assert not t2.gave_up and t2.sitting_out is None
    assert t2cam.exposures_started > n2, (
        f"T2: no exposure after its mount stopped slewing at {t_fault - t0:.0f} s"
    )


#: MINERVA's calibration plan (sites/calibration.example.json's shape):
#: biases and darks on both telescopes and the spectrograph's own biases and
#: darks, one job, led by t1.
MORNING_SPEC = [{"kind": "bias", "exptime": 0, "n": 5}, {"kind": "dark", "exptime": 300.0, "n": 3}]


@pytest.mark.parametrize("plan_kind", ["calibration", "static"])
async def test_calibrations_while_the_spectrograph_is_marked_down(make_rig, tmp_path, plan_kind):
    """MINERVA roof-closed dry run 2026-12-04 (robofast 20c9f8e): in the
    morning calibrations (their own sequencer run) the KiwiSpec jobs failed
    3 times in 12 s and the spectrograph was marked down. The calibration
    plan got its ``spectrograph calibration`` back as ``failed`` (re-queued
    at the front), the sequencer handed it out again, refused it ("the
    spectrograph is marked down") and so on, about every 0.5 ms for two
    hours: a 13 GB log, the harness gave up on the run, and the kernel
    killed the night for its memory (13.8 GB).

    Here, at the shipped timings, the spectrograph fails every job from the
    start (the calibration plan and a static plan of the same frames, both
    with no ``set_spectrograph_available``): the run must end, with the
    telescopes' own biases and darks taken, a bounded number of tries of
    the spectrograph calibration, and within a bounded simulated time."""
    darks = [[300.0, 2]]
    spec_frames = [dict(f) for f in MORNING_SPEC]
    if plan_kind == "calibration":
        plan = CalibrationPlan(["t1", "t2"], biases=3, darks=darks, spectrograph=spec_frames)
    else:
        cal = {
            "name": "spectrograph calibration",
            "kind": "spectrograph_calibration",
            "light": False,
            "exptime": 0.0,
            "calibration": spec_frames,
            "telescopes": ["t1"],
        }
        plan = StaticPlan(
            [cal, {"name": "bias", "exptime": 0.0, "count": 3, "light": False}], ["t1", "t2"]
        )
    rig = make_rig(
        safety=SHIPPED_SAFETY, seq=SHIPPED_SEQ, command_timeout=5.0, telescopes=2, plan=plan
    )
    seqr = rig.sequencer
    spec = seqr.spectrograph = OutageSpectrograph(rig.timeline)
    # Every job fails (the service's view); once the spectrograph is marked
    # down, the spectrograph PC's server no longer answers at all (on the
    # night its listener died), so the recovery checks fail too.
    spec.fail_next = "SI Image not answering"
    mark_down = seqr._spectrograph_mark_down

    def mark_down_then_die(why):
        spec.mode = "down"
        mark_down(why)

    seqr._spectrograph_mark_down = mark_down_then_die
    seqr.spectra = SpectrumRecorder(tmp_path / "spectra", "minerva", MTHOPKINS, "kiwispec")
    t0 = time.monotonic()
    await rig.start()
    # The night's harness gives a calibration run 7800 s; this one must end
    # well before (its own frames take ~20 min of darks).
    await asyncio.wait_for(asyncio.shield(rig.tasks[-1]), 2 * 3600.0)
    took = time.monotonic() - t0
    tl = rig.timeline
    starts = [e for e in tl.events("target_start", "seq")]
    cal_starts = [e for e in starts if e.detail["target"] == "spectrograph calibration"]
    assert seqr.spectrograph_down is not None
    assert len(tl.events("spectrograph_down", "seq")) == 1
    assert len(cal_starts) <= SPEC.spectrograph_max_failures, len(cal_starts)
    assert len(starts) < 50, f"{len(starts)} target starts"
    assert len(tl.events("spectrograph_error", "seq")) == SPEC.spectrograph_max_failures
    assert tl.events("spectrograph_skipped", "seq")
    assert took < 3600.0, f"the run took {took:.0f} s"
    # The telescopes' own calibrations were taken; nobody gave up; the
    # roof stayed shut.
    assert ("t1", "bias", "complete", 3) in plan.history
    assert ("t2", "bias", "complete", 3) in plan.history
    if plan_kind == "calibration":
        assert ("t2", "dark300", "complete", 2) in plan.history
    assert all(u.finished and not u.gave_up for u in seqr.units.values())
    assert not tl.events("lease_granted")


async def test_the_spectrograph_server_hangs_mid_night(make_rig, tmp_path):
    """MINERVA 2026-12-03/04: the legacy ``spectrograph_server.py`` on the
    spectrograph PC hung (its listener stopped in a site network outage, the
    process alive): every command got ``[Errno 104] Connection reset by
    peer``, three spectra failed, the sequencer marked the spectrograph down
    and re-checked it every 5 min, and only a person (killing the process,
    running its scheduled task) brought it back.

    Here, at the shipped timings, MINERVA's RV night with the spectrograph's
    restart hook (one a night): the server hangs 2 h in. Spectroscopy is
    taken offline, the hook runs once (never while a spectrum exposes), the
    check passes, spectra resume and complete. It hangs again 2 h later: its
    one restart is used, so the hook does not run again, a person is asked
    (critical), the spectrograph stays down and imaging goes on."""
    from robofast.sequencer import SpectrographRestart

    forever = {"min_interval": 0}
    born = time.monotonic()
    rv = _rv_group("rv", priority=2.0)
    rv["requests"][0].setdefault("extra_params", {}).update(cadence=forever, max_attempts=10**6)
    plan = make(
        [
            group(
                "a", telescopes=["t1"], exptime=300.0, count=3, cadence=forever, max_attempts=10**6
            ),
            group(
                "b", telescopes=["t2"], exptime=300.0, count=3, cadence=forever, max_attempts=10**6
            ),
            rv,
        ],
        limits=_limits(),
        instruments=KIWISPEC,
        clock=lambda: MIDNIGHT + timedelta(seconds=(time.monotonic() - born) / 100.0),
    )
    rig = make_rig(safety=SHIPPED_SAFETY, seq=SHIPPED_SEQ, command_timeout=5.0, telescopes=2,
                   plan=plan)  # fmt: skip
    rig.dome._travel = TRAVEL
    for tel in rig.tels:
        tel._slew_time, tel._park_time = 30.0, 40.0
    seqr = rig.sequencer
    spec = seqr.spectrograph = OutageSpectrograph(rig.timeline)
    seqr.spectra = SpectrumRecorder(tmp_path / "spectra", "minerva", MTHOPKINS, "kiwispec")
    for name in ("t1", "t2"):
        seqr.units[name].guider = CloudyGuider(rig.timeline, name)
    # MINERVA's (sites/minerva/aqawan1.json): one restart a night.
    seqr.spectrograph_restart = SpectrographRestart(
        {"command": ["/usr/local/lib/robofast/hooks/kiwispec-restart"]},
        timeout=300.0,
        settle=10.0,
        max_restarts=1,
        min_interval=1800.0,
    )
    hooks: list[tuple[float, dict | None]] = []

    async def hook(spec_hook, timeout):
        # The site hook: kill the hung process, run the scheduled task, and
        # exit once the server listens again (it re-initializes the iodine
        # stage: ~50 s).
        hooks.append((time.monotonic(), spec.running()))
        await asyncio.sleep(50.0)
        spec.mode = None
        return "spectrograph_server.py listening on 44445"

    seqr.restart_hook = hook
    tl = rig.timeline
    serve = asyncio.create_task(plan.serve())
    await rig.start()
    t0 = time.monotonic()
    try:
        await asyncio.sleep(2 * 3600.0)
        assert rig.dome_open() and tl.events("spectrum_done", "seq")
        await spec.lose_server()
        t_hang = time.monotonic()
        await asyncio.sleep(2 * 3600.0)
        assert spec.mode is None and seqr.spectrograph_down is None
        refused_first = spec.refused
        await spec.lose_server()
        t_hang2 = time.monotonic()
        images = rig.cams[0].exposures_started + rig.cams[1].exposures_started
        await asyncio.sleep(3600.0)
    finally:
        serve.cancel()
    rel = lambda t: f"{t - t0:.0f}s"  # noqa: E731
    downs = [e.t for e in tl.events("spectrograph_down", "seq")]
    ups = [e.t for e in tl.events("spectrograph_up", "seq")]
    restarts = tl.events("spectrograph_restart", "seq")
    done = [e.t for e in tl.events("spectrum_done", "seq")]
    # Offline after at most spectrograph_max_failures spectra.
    assert refused_first <= SPEC.spectrograph_max_failures
    assert len(downs) == 2 and t_hang < downs[0] < t_hang2 < downs[1]
    # The hook ran once, at a check after it was marked down, with nothing
    # exposing; the check after it passed (no person).
    assert len(hooks) == 1, [rel(t) for t, _ in hooks]
    when, running = hooks[0]
    assert downs[0] < when < downs[0] + SPEC.spectrograph_recovery_interval + 60
    assert running is None
    [r] = restarts
    assert r.detail["ok"] is True and "listening" in r.detail["output"]
    assert "Errno 104" in r.detail["why"]
    assert len(ups) == 1 and r.t < ups[0] < r.t + 60, (rel(r.t), [rel(t) for t in ups])
    # Spectra resume and complete after the restart.
    assert [t for t in done if ups[0] < t < t_hang2], f"no spectrum after {rel(ups[0])}"
    # The second hang: no second restart; a person is asked, once; it stays
    # down, and imaging goes on.
    [ex] = tl.events("spectrograph_restart_exhausted", "seq")
    assert ex.t > downs[1] and ex.detail["level"] == "critical"
    assert seqr.spectrograph_down is not None
    assert not [t for t in done if t > downs[1] + 60]
    assert rig.cams[0].exposures_started + rig.cams[1].exposures_started > images


async def test_a_network_blip_mid_spectrum(make_rig, tmp_path):
    """MINERVA 2026-12-11 04:52-04:54 MST: a ~30 s network blip (every
    service behind the old gateway's tunnels timed out) dropped every
    telescope from its spectrum: T1 on one ``Tracking`` read (a PWI
    server's 0x502 ReadTimeout), T2 and T4 on their guiders, failed by a
    mount and a camera timeout. With every member dropped the spectrum was
    aborted: T4's 23 minutes into 30, and T1+T2's HIP49973.

    Here, at the shipped timings (``spectrum_grace`` 60 s), MINERVA's RV
    night: 1 h in, while a spectrum exposes, both mounts and both guiders
    stop answering for 20 s. Nobody drops and the spectrum completes. Later
    a blip longer than the grace (120 s) drops both, once the grace has run
    out, the spectrum is aborted as before, and spectra resume after it."""
    from tests.core.test_rv_spectra import _guider_blip

    forever = {"min_interval": 0}
    born = time.monotonic()
    rv = _rv_group("rv", priority=2.0)
    rv["requests"][0].setdefault("extra_params", {}).update(cadence=forever, max_attempts=10**6)
    plan = make(
        [rv],
        limits=_limits(),
        instruments=KIWISPEC,
        clock=lambda: MIDNIGHT + timedelta(seconds=(time.monotonic() - born) / 100.0),
    )
    rig = make_rig(safety=SHIPPED_SAFETY, seq=SHIPPED_SEQ, command_timeout=5.0, telescopes=2,
                   plan=plan)  # fmt: skip
    rig.dome._travel = TRAVEL
    for tel in rig.tels:
        tel._slew_time, tel._park_time = 30.0, 40.0
    seqr = rig.sequencer
    spec = seqr.spectrograph = OutageSpectrograph(rig.timeline)
    seqr.spectra = SpectrumRecorder(tmp_path / "spectra", "minerva", MTHOPKINS, "kiwispec")
    rig.guiders = []
    for name in ("t1", "t2"):
        rig.guiders.append(CloudyGuider(rig.timeline, name))
        seqr.units[name].guider = rig.guiders[-1]
    tl = rig.timeline

    async def exposing(for_s: float) -> dict:
        """The next science job, once it has exposed ``for_s`` seconds."""
        while (job := spec.running()) is None:
            await asyncio.sleep(1.0)
        await asyncio.sleep(for_s)
        assert spec.running() is job, "the spectrum ended early"
        return job

    async def blip(seconds: float) -> float:
        t = time.monotonic()
        until = [t + seconds]
        for tel, g in zip(rig.tels, rig.guiders, strict=True):
            tel.hang()
            g.check = g.__class__.check.__get__(g)  # undo an earlier blip
            _guider_blip(g, until)
        await asyncio.sleep(seconds)
        for tel in rig.tels:
            tel.unhang()
        return t

    serve = asyncio.create_task(plan.serve())
    await rig.start()
    t0 = time.monotonic()
    try:
        await asyncio.sleep(3600.0)
        assert rig.dome_open() and tl.events("spectrum_done", "seq")
        job = await exposing(120.0)
        t_blip = await blip(20.0)
        while job["state"] == "running":
            await asyncio.sleep(1.0)
        t_end = time.monotonic()
        assert job["state"] == "done", job
        assert not [e for e in tl.events("spectrum_dropped", "seq") if e.t >= t_blip], (
            f"dropped in a 20 s blip at {t_blip - t0:.0f}s"
        )
        assert {e.detail["telescope"] for e in tl.events("spectrum_blip", "seq")} == {"t1", "t2"}
        # A blip longer than the grace drops the feed, as before. Early in
        # the exposure (under spectrum_keep_after, 120 s, by the time the
        # grace runs out) it is aborted; later it would be stopped and kept
        # (test_rv_spectra: a_lost_feed_stops_and_keeps_the_exposure).
        job2 = await exposing(30.0)
        t_blip2 = await blip(120.0)
        while job2["state"] == "running":
            await asyncio.sleep(1.0)
        await asyncio.sleep(1800.0)
    finally:
        serve.cancel()
    assert t_end > t_blip
    assert job2["state"] == "aborted", job2
    drops = [e for e in tl.events("spectrum_dropped", "seq") if e.t >= t_blip2]
    assert {e.detail["telescope"] for e in drops} == {"t1", "t2"}
    grace, check = SPEC.spectrum_grace, SPEC.spectrum_check_interval
    for e in drops:
        # Once the grace ran out: a check interval and a read timeout later at most.
        assert grace <= e.t - t_blip2 <= grace + check + 5.0 + 1.0, (e.t - t_blip2, e.detail)
    assert [e for e in tl.events("spectrum_done", "seq") if e.t > t_blip2 + 120.0], (
        "no spectrum after the long blip"
    )


#: A site mode that never opens (MINERVA's ``hold``: the supervisor grants no
#: lease, by design), the plan running as in ``robotic``.
HOLD = {
    "mode": "hold",
    "modes": {
        "hold": {"open": False, "observe": "plan", "requests": True, "attended_only": False},
    },
}


async def test_a_night_held_closed_ends_at_the_nights_end(make_rig):
    """A closed-roof rehearsal on real hardware (robofast 577d2da): both
    enclosures' supervisors in a mode that never opens (so every lease is
    refused, one also with a latched E-STOP fault). The night process went
    into its closed phase at Sun -6 (``closed_idle`` once a minute, the
    plan's twilight), and at Sun -12 the plan had light work, so it asked for
    a lease and waited in ``request_open``, refused every 5 s, for 34 h: no
    timeline event, no end at Sun -12 rising, no morning calibrations.

    Here, at the shipped timings, the night from Sun -6 setting to past Sun
    -12 rising on MINERVA's site and real sky, with a dispatch plan whose
    target is up all night and a supervisor that refuses every lease: the
    sequencer waits for a lease all night (logging it), withdraws the request
    once the plan is over and returns at Sun -12 rising, cleanly (no operator
    needed: the morning calibrations run), the enclosure never opened."""
    from robofast import sky

    start = datetime(2026, 12, 6, 0, 46, 17, tzinfo=UTC)  # Sun -6, setting
    born = time.monotonic()
    plan = make(
        [
            # Circumpolar at Mt. Hopkins (alt 27-37 deg): light work all night.
            group("polar", dec=85.0, telescopes=["t1"], exptime=300.0, count=3,
                  cadence={"min_interval": 0}, max_attempts=10**6),
        ],
        clock=lambda: start + timedelta(seconds=time.monotonic() - born),
    )  # fmt: skip
    rig = make_rig(safety=SHIPPED_SAFETY, seq=SHIPPED_SEQ, command_timeout=5.0, plan=plan,
                   modes=HOLD)  # fmt: skip
    rig.dome._travel = TRAVEL
    rig.tel._slew_time, rig.tel._park_time = 30.0, 40.0
    seqr, tl = rig.sequencer, rig.timeline
    await rig.start()
    night = rig.tasks[-1]
    # Sun -12 rising is about 12.4 h after Sun -6 setting in December.
    done, _ = await asyncio.wait({night}, timeout=14 * 3600.0)
    end = plan.clock()
    assert done, f"the night did not end by {end:%H:%M}Z (waiting for a lease?)"
    night.result()
    sun_end = sky.sky_now(MINERVA, end)
    sun_before = sky.sky_now(MINERVA, end - timedelta(seconds=180))
    assert sun_end.sun_rising and sun_end.sun_alt > -12.0 > sun_before.sun_alt, (
        f"ended at {end:%H:%M}Z, Sun {sun_end.sun_alt:.1f} deg"
    )
    assert not seqr.needs_operator  # exit 0: the morning calibrations run
    assert tl.events("plan_exhausted", "seq")
    [withdrawn] = tl.events("lease_request_withdrawn", "seq")
    assert withdrawn.t > born + 11 * 3600.0
    # It waited for a lease all night, and said so (not 34 h of silence).
    waiting = [e.t for e in tl.events("lease_waiting", "seq")]
    assert len(waiting) > 10 * 60 and max(b - a for a, b in itertools.pairwise(waiting)) < 120
    assert not tl.events("lease_granted") and rig.dome.opens == 0 and rig.dome_closed()
    assert rig.supervisor.outstanding() is None


async def test_a_night_under_noncritical_enclosure_errors(make_rig):
    """MINERVA Aqawan 2, 2026-12-07: the PAC reports ``Error=TRUE`` all the
    time (its smoke-detector supply and panel fan-speed sensors have been
    broken for years) and refuses ``CLEAR_ERRORS``. JDE: operate under such
    errors. The Aqawan server marks them ``errors_noncritical`` on its fault
    channel (``noncritical_errors``); before that, every pass read
    "enclosure reports Error", so the enclosure never opened all night.

    Here, at the shipped timings with MINERVA's fault channel: the listed
    errors are present all night. The enclosure opens, nothing alarms about
    the enclosure, and both telescopes observe; 6 h in, an error that is not
    listed appears: a fault as before, and the enclosure closes within a
    poll, a read, the dome timeout and the travel, and stays closed."""
    forever = {"min_interval": 0}
    plan = make(
        [
            group(
                "a", telescopes=["t1"], exptime=300.0, count=3, cadence=forever, max_attempts=10**6
            ),
            group(
                "b", telescopes=["t2"], exptime=300.0, count=3, cadence=forever, max_attempts=10**6
            ),
        ]
    )  # fmt: skip
    rig = make_rig(
        safety={**SHIPPED_SAFETY, **FAULT_CHANNEL},
        seq=SHIPPED_SEQ,
        command_timeout=5.0,
        telescopes=2,
        plan=plan,
    )
    rig.dome._travel = TRAVEL
    for tel in rig.tels:
        tel._slew_time, tel._park_time = 30.0, 40.0
    listed = ["DUPS_TVS", "SmokeAlarmPower", "PanelFansUnderSpd"]
    chan: dict[str, Any] = {"names": listed}
    dome_action = rig.dome.Action

    def faults_action(name: str, parameters: str = "") -> str:
        if name != "Faults":
            return dome_action(name, parameters)
        names = chan["names"]
        return json.dumps(
            {
                "fault": False,
                "error": True,
                "faults": None,
                "errors": "Success=TRUE, " + ", ".join(f"{n} 2026/11/25,21:21:35" for n in names),
                "estop": False,
                "errors_noncritical": set(names) <= set(listed),
                "error_names": names,
            }
        )

    rig.dome.Action = faults_action
    sup, tl = rig.supervisor, rig.timeline
    serve = asyncio.create_task(plan.serve())
    await rig.start()
    open_samples: list[float] = []
    closed_after: list[float] = []
    try:
        for _ in range(6 * 3600):
            await asyncio.sleep(1.0)
            open_samples.append(1.0 if rig.dome_open() else 0.0)
        assert sup.fault is None and "SmokeAlarmPower" in (
            sup.status()["enclosure_errors_noncritical"] or ""
        )
        images = rig.cams[0].exposures_started, rig.cams[1].exposures_started
        alarms = list(sup.alarms)
        chan["names"] = [*listed, "MotorOverCurrent"]
        t_crit = time.monotonic()
        while not rig.dome_closed() and time.monotonic() - t_crit < 600:
            await asyncio.sleep(1.0)
        closed_after.append(time.monotonic() - t_crit)
        for _ in range(3600):
            await asyncio.sleep(1.0)
            assert rig.dome_closed(), f"reopened {time.monotonic() - t_crit:.0f} s after"
    finally:
        serve.cancel()
    # Opened after the start's reopen hold, and never closed again until the
    # critical error.
    first = open_samples.index(1.0)
    assert first < SHIPPED_SAFETY["reopen_hold"] + 300, f"first open at {first} s"
    closed = [t for t, x in enumerate(open_samples) if t > first and not x]
    assert not closed, f"closed at {closed[0]} s under non-critical errors"
    assert all(n > 20 for n in images), images
    assert not [a for a in alarms if "enclosure" in a.lower()], alarms[:5]
    assert tl.events("enclosure_errors_noncritical")
    sp = SHIPPED_SAFETY
    bound = sp["poll_interval"] + sp["read_timeout"] + sp["dome_timeout"] + TRAVEL + 5
    assert closed_after[0] <= bound, f"closed {closed_after[0]:.0f} s after a critical error"
    assert "MotorOverCurrent" in (sup.fault or "")


@pytest.mark.parametrize("estop", ["released", "pressed"])
async def test_a_night_with_a_latched_estop(make_rig, estop):
    """MINERVA Aqawan 1, 2026-12-05 to 12-08: an E-stop latched in the PAC.
    The E-stop itself was reset at the enclosure on 12-07, but the PAC kept
    the latched ``Estop`` fault until a ``CLEAR_FAULTS`` was sent by hand on
    12-08 (it cleared at once, for good); the supervisor treated the stale
    latch as a fault all along, and in an operator mode automatic clearing
    is off. Legacy MINERVA sent ``CLEAR_FAULTS`` on every pass of its 14 s
    dome loop (``domeControl.py``), so the latch would have gone within a
    pass. JDE 2026-12-08: match legacy.

    Two enclosures, each a supervisor and its own telescope, with the Aqawan
    server's enclosure logic (its routine clear at the shipped 14 s) over
    the PAC simulator as the fault channel, at the shipped timings. The night
    starts with an ``Estop`` latched in enclosure A. ``released``: the
    routine clear clears it, nobody steps in, and both enclosures observe.
    ``pressed`` (its cause persists): A stays closed all night with one
    critical alarm, and B observes."""
    night = 4 * 3600
    rigs, sims, aqs = [], [], []
    for name in ("aqawan1", "aqawan2"):
        rig = make_rig(
            safety={**SHIPPED_SAFETY, **FAULT_CHANNEL},
            seq=SHIPPED_SEQ,
            command_timeout=5.0,
            exptime=300.0,
        )
        rig.dome._travel = TRAVEL
        rig.tel._slew_time, rig.tel._park_time = 30.0, 40.0
        sim = AqawanSim(heartbeat_timeout=None)
        aq = Aqawan(InProcessPAC(sim), AqawanConfig.from_dict({"name": name, "open_order": [1, 2]}))  # type: ignore[arg-type]
        rigs.append(rig)
        sims.append(sim)
        aqs.append(aq)
    sims[0].set_fault("Estop", clearable=estop == "released")
    chans: list[str] = ["", ""]

    def channel(i: int):
        dome_action = rigs[i].dome.Action

        def faults_action(name: str, parameters: str = "") -> str:
            if name != "Faults":
                return dome_action(name, parameters)
            return chans[i]

        return faults_action

    async def serve_channel(i: int) -> None:
        while True:
            chans[i] = json.dumps(await aqs[i].faults())
            await asyncio.sleep(1.0)

    tasks = [asyncio.create_task(aq.routine_clear_loop()) for aq in aqs]
    tasks += [asyncio.create_task(serve_channel(i)) for i in range(2)]
    for i, rig in enumerate(rigs):
        rig.dome.Action = channel(i)
    await asyncio.sleep(2.0)  # the Aqawan servers start before the supervisors
    for rig in rigs:
        await rig.start()
    opened = [0, 0]
    try:
        for _ in range(night):
            await asyncio.sleep(1.0)
            for i, rig in enumerate(rigs):
                opened[i] += rig.dome_open()
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for aq in aqs:
            await aq.shutdown()

    def estop_alarms(rig) -> list[str]:
        return [
            e.detail["msg"]
            for e in rig.timeline.events("alarm")
            if e.detail["msg"].startswith("E-STOP")
        ]

    b = rigs[1]
    assert opened[1] > night - SHIPPED_SAFETY["reopen_hold"] - 600, opened
    assert b.cam.exposures_started > 20 and not estop_alarms(b)
    a = rigs[0]
    if estop == "released":
        assert sims[0].fault is None
        assert opened[0] > night - SHIPPED_SAFETY["reopen_hold"] - 600, opened
        assert a.cam.exposures_started > 20
        assert not estop_alarms(a) and a.supervisor.fault is None
        [ev] = a.timeline.events("enclosure_routine_clear")
        assert ev.detail["cleared"] == "Faults=Estop"
    else:
        assert sims[0].fault == "Estop" and opened[0] == 0
        assert a.cam.exposures_started == 0
        [alarm] = estop_alarms(a)  # one, all night
        assert "could not clear it" in alarm
        assert not a.timeline.events("enclosure_routine_clear")
    for sim in sims:
        cmds = sim.commands()
        # Legacy's cadence, and nothing but CLEAR_FAULTS beyond the queries.
        assert cmds.count("CLEAR_FAULTS") >= night / 14.0 - 5
        assert set(cmds) <= {"STATUS", "GET_FAULTS", "CLEAR_FAULTS"}, set(cmds)


class _FreezePDU:
    """The PDU of a mount that freezes: a power cycle of its outlet clears
    the freeze, unless ``dead`` (the hardware stays broken until the test
    says so)."""

    tels: ClassVar[dict[str, Any]] = {}
    cycles: ClassVar[list[float]] = []
    dead = False

    def __init__(self, address: str) -> None:
        self.tel = _FreezePDU.tels[address]

    async def cycle(self, switch: int, action: str = "PowerCycle") -> None:
        await self.off(switch)
        await self.on(switch)

    async def off(self, switch: int) -> None:
        _FreezePDU.cycles.append(time.monotonic())

    async def on(self, switch: int) -> None:
        if not _FreezePDU.dead:
            self.tel.unfail()


def _freeze_ladder(name: str, tel: Any) -> RecoveryLadder:
    """A mount that only a power cycle of its outlet brings back (MINERVA T4
    2026-12-18): reconnect does nothing, the cycle (at most one per
    ``min_interval``, 1800 s) clears it."""
    address = f"pdu-{name}:1"
    _FreezePDU.tels[address] = tel
    return RecoveryLadder.from_config(
        name,
        {
            "telescope": {
                "steps": ["reconnect", "powercycle"],
                "powercycle": {"pdu": address, "switch": 1, "boot_time": 60.0},
                "max_powercycles": None,
                "verify_timeout": 30.0,
            }
        },
        pdu=_FreezePDU,
    )


async def test_regression_20261218_a_mount_that_freezes_three_times_stays_in_the_night(make_rig):
    """MINERVA T4, night 2026-12-17/18 (and the guiders, 2026-12-17 01:39
    UTC): a fault soon after a power cycle that worked ran no rung at all,
    the ladder reported itself exhausted, and the telescope gave up for the
    night; a relaunch restored the give-up. JDE 2026-12-18: a telescope that
    excludes itself for the whole night is a failure; it may sit an
    observation out, and must be ready for the next one.

    Here, at the shipped timings: T2's mount freezes three times, at 1 h, at
    5 h (4 h later) and at 5 h 25 min (25 min later, inside escalate_window
    and inside the power cycle's min_interval). Only a power cycle clears it.
    The first two climb to the cycle and T2 observes on. The third: the
    cycle is refused (min_interval), the ladder is exhausted, T2 sits out
    while T1 observes on; at a later observation boundary, past
    min_interval, its ladder runs again, the cycle brings it back, and T2
    rejoins and takes the next observation. It never gives up for the
    night. Before: the third freeze gave T2 up for the night."""
    plan = make(
        [
            group(
                "a", telescopes=["t1"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
            group(
                "b", telescopes=["t2"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
        ]
    )  # fmt: skip
    rig = make_rig(
        safety=SHIPPED_SAFETY, seq=SHIPPED_SEQ, command_timeout=5.0, telescopes=2, plan=plan
    )
    rig.dome._travel = TRAVEL
    for tel in rig.tels:
        tel._slew_time, tel._park_time = 30.0, 40.0
    t2tel, t2cam = rig.tels[1], rig.cams[1]
    _FreezePDU.cycles, _FreezePDU.dead = [], False
    t2 = rig.sequencer.units["t2"]
    t2.recovery = _freeze_ladder("t2", t2tel)
    tl = rig.timeline
    serve = asyncio.create_task(plan.serve())
    await rig.start()
    t0 = time.monotonic()
    counts = []
    try:
        for at in (3600.0, 5 * 3600.0, 5 * 3600.0 + 1500.0):
            await asyncio.sleep(t0 + at - time.monotonic())
            counts.append(t2cam.exposures_started)
            t2tel.fail("t2 mount frozen: no answer")
        await asyncio.sleep(t0 + 7 * 3600.0 - time.monotonic())
        counts.append(t2cam.exposures_started)
        await asyncio.sleep(t0 + 8 * 3600.0 - time.monotonic())
    finally:
        serve.cancel()
    counts.append(t2cam.exposures_started)
    # T2 took observations after each freeze (before the next), and in the
    # last hour, well after the third.
    assert all(b > a for a, b in itertools.pairwise(counts)), counts
    assert not t2.gave_up and not tl.events("giving_up", "seq")
    assert t2.sitting_out is None
    [out] = tl.events("sitting_out", "seq")
    assert out.detail["telescope"] == "t2" and not out.detail["readmit_required"]
    assert "exhausted" in out.detail["reason"]
    [back] = tl.events("rejoined", "seq")
    assert "recovered by powercycle" in back.detail["how"]
    # Back within min_interval and a recheck of the refused cycle.
    assert back.t - out.t < 1800.0 + SequencerConfig().sit_out_recheck + 600.0
    assert len(_FreezePDU.cycles) == 3
    # T1 was never held up.
    assert rig.cams[0].exposures_started > 60


async def test_regression_20261218_a_lone_telescope_closes_recovers_and_reopens(make_rig):
    """JDE 2026-12-18: with every telescope of an enclosure out, the
    enclosure closes, but the sequencer keeps checking and reopens when one
    rejoins (before, the night was over when every telescope gave up).

    Here, at the shipped timings, one telescope alone: its mount freezes 1 h
    in and stays broken for 2 h (no power cycle helps). Its ladder is
    exhausted; it sits out; the generation ends and the enclosure closes.
    It is checked every ``sit_out_recheck`` (its ladder again, within its
    guards). Once the hardware works again its check passes, it rejoins, a
    lease is asked for and granted, the enclosure reopens and it
    observes."""
    plan = make(
        [
            group(
                "a", telescopes=["t1"], exptime=300.0, count=3, cadence={"min_interval": 0},
                max_attempts=10**6,
            ),
        ]
    )  # fmt: skip
    rig = make_rig(
        safety=SHIPPED_SAFETY, seq=SHIPPED_SEQ, command_timeout=5.0, telescopes=1, plan=plan
    )
    rig.dome._travel = TRAVEL
    tel, cam = rig.tels[0], rig.cams[0]
    tel._slew_time, tel._park_time = 30.0, 40.0
    _FreezePDU.cycles, _FreezePDU.dead = [], True
    unit = rig.sequencer.units["t1"]
    unit.recovery = _freeze_ladder("t1", tel)
    tl = rig.timeline
    serve = asyncio.create_task(plan.serve())
    await rig.start()
    night = rig.tasks[-1]
    t0 = time.monotonic()
    try:
        await asyncio.sleep(3600.0)
        assert rig.dome_open() and cam.exposures_started > 0
        tel.fail("t1 mount frozen: no answer")
        await asyncio.sleep(1800.0)
        assert unit.sitting_out is not None and rig.dome_closed()
        assert not night.done(), "the night ended with its only telescope sitting out"
        await asyncio.sleep(t0 + 3 * 3600.0 - time.monotonic())
        _FreezePDU.dead = False
        tel.unfail()  # the hardware works again
        t_fixed, n = time.monotonic(), cam.exposures_started
        opens = rig.dome.opens
        await asyncio.sleep(SHIPPED_SAFETY["reopen_hold"] + 3600.0)
    finally:
        serve.cancel()
    assert not unit.gave_up and unit.sitting_out is None
    [back] = tl.events("rejoined", "seq")
    assert back.t - t_fixed <= SequencerConfig().sit_out_recheck + 60.0
    assert rig.dome.opens > opens and cam.exposures_started > n
    assert not tl.events("giving_up", "seq") and not tl.events("night_over", "seq")


@pytest.mark.parametrize("seed", range(3))
async def test_a_pwi2_status_freeze_forces_the_fau_focus_in_predict_mode(make_rig, tmp_path, seed):
    """PWI2's status can freeze for hours (constant values republished with
    fresh times), then report all zeros. With ``fau_autofocus_policy:
    "predict"`` the FAU focus must then be measured, never skipped on a
    prediction from frozen values: once a value has not changed for
    ``focus_value_stale_after`` it is not believed, sigma is infinite, and
    the measurement is forced; zeros are never believed. Before the freeze
    the prediction does skip (the scenario has teeth)."""
    from tests.core.test_focus_predict import PredictingGuider

    rng = random.Random(seed)
    forever = {"min_interval": 0}
    born = time.monotonic()
    rv = _rv_group("rv", priority=2.0)
    rv["requests"][0].setdefault("extra_params", {}).update(cadence=forever, max_attempts=10**6)
    plan = make(
        [rv],
        limits=_limits(),
        instruments=KIWISPEC,
        clock=lambda: MIDNIGHT + timedelta(seconds=(time.monotonic() - born) / 100.0),
    )
    seq = {**SHIPPED_SEQ, "fau_autofocus_policy": "predict", "pwi_status_interval": 0}
    rig = make_rig(safety=SHIPPED_SAFETY, seq=seq, command_timeout=5.0, telescopes=2,
                   plan=plan)  # fmt: skip
    rig.dome._travel = TRAVEL
    for tel in rig.tels:
        tel._slew_time, tel._park_time = 30.0, 40.0
    seqr = rig.sequencer
    seqr.spectrograph = OutageSpectrograph(rig.timeline)
    seqr.spectra = SpectrumRecorder(tmp_path / "spectra", "minerva", MTHOPKINS, "kiwispec")
    guiders = {}
    for name in ("t1", "t2"):
        guiders[name] = seqr.units[name].guider = PredictingGuider(rig.timeline, name)
    tl = rig.timeline
    stale = seqr.config.focus_value_stale_after
    t0 = time.monotonic()
    freeze = t0 + rng.uniform(5400.0, 7200.0)  # the status freezes
    zeros = freeze + stale + rng.uniform(1200.0, 2400.0)  # then reports zeros
    thaw = zeros + rng.uniform(1200.0, 1800.0)
    end = thaw + 1800.0
    frozen: dict[str, tuple[float, float]] = {}

    async def pwi_status() -> None:
        """PWI's OTA status and altitude every 15 s, as the sequencer's
        PWI telemetry publishes them (its own loop is off here)."""
        while True:
            now = time.monotonic()
            for i, name in enumerate(("t1", "t2")):
                h = (now - t0) / 3600.0
                alt = 60.0 + 10.0 * math.sin(h / 2.0 + i)  # slowly, ~5 deg/h
                m1 = 12.0 - 0.6 * h + 0.01 * i
                if freeze <= now < zeros:
                    alt, m1 = frozen.setdefault(name, (alt, m1))
                elif zeros <= now < thaw:
                    alt, m1 = 0.0, 0.0
                seqr.registry.publish(f"{name}.tel.alt", round(alt, 4), max_age=45.0)
                seqr.registry.publish(f"{name}.ota.m1_temp", round(m1, 2), max_age=45.0)
            await asyncio.sleep(15.0)

    serve = asyncio.create_task(plan.serve())
    pub = asyncio.create_task(pwi_status())
    await rig.start()
    try:
        while time.monotonic() < end:
            await asyncio.sleep(60.0)
    finally:
        serve.cancel()
        pub.cancel()
    skips = [
        e
        for e in tl.events("fau_autofocus_skipped", "seq")
        if e.detail.get("reason") == "predicted"
    ]
    assert [e for e in skips if e.t < freeze], "no predicted skip before the freeze"
    bad = [e for e in skips if freeze + stale + 20.0 <= e.t < thaw]
    assert not bad, [(e.t - freeze, e.detail) for e in bad]
    forced = [
        e for e in tl.events("fau_autofocus_forced", "seq") if freeze + stale + 20.0 <= e.t < thaw
    ]
    assert forced, "no FAU focus decision in the frozen window"
    for e in forced:
        assert "sigma" in e.detail["reasons"] and e.detail["sigma"] == "inf", e.detail
        assert e.detail["inputs"].get("invalid"), e.detail
    assert any("exactly 0" in str(e.detail["inputs"]["invalid"]) for e in forced if e.t >= zeros)
    assert any("stale" in str(e.detail["inputs"]["invalid"]) for e in forced if e.t < zeros)
    # Spectra went on throughout, measured.
    assert [e for e in tl.events("spectrum_done", "seq") if e.t > zeros]
    assert all(g.focus_calls > 0 for g in guiders.values())
