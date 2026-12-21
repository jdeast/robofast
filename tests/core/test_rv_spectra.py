"""Spectra in the sequencer (fakes): telescopes feeding one fiber spectrum,
dropping out, cleanup, spectrograph calibrations; and the spectrum metadata
(barycentric correction, sidecars)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

import pytest

from robofast.clock import NightRule
from robofast.devices.kiwispec_client import KiwiSpecBusy, KiwiSpecError
from robofast.guider.base import GuiderError
from robofast.plan import CalibrationPlan, Observation, StaticPlan
from robofast.sky import Site
from robofast.spectra import SpectrumRecorder, barycentric, propagate
from robofast.testing.checks import wait_until

pytestmark = pytest.mark.virtual_time


def tlimits(**kw):
    """TelescopeLimits with the test suite's generic values (no defaults in core)."""
    from robofast.dispatch import TelescopeLimits

    return TelescopeLimits(**{"instruments": ["imager"], "min_alt": 21.0, "max_alt": 83.0, **kw})


MTHOPKINS = Site(31.680407, -110.878977, 2316.0)
TARGET = {"name": "HD 10700", "ra_hours": 1.7345, "dec_deg": -15.9375, "pm_ra": -1729.7}


class FakeSpectrograph:
    """The spectrograph service's API in memory. Each frame "exposes" for
    its exptime (``scale`` x), then reads out for ``readout``; every call is
    logged to the rig's timeline (source ``spectrograph``)."""

    def __init__(self, timeline, *, scale: float = 1.0, readout: float = 0.05) -> None:
        self.timeline = timeline
        self.scale, self.readout = scale, readout
        self.jobs: dict[int, dict] = {}
        self.tasks: dict[int, asyncio.Task] = {}
        self.calls: list[tuple[str, dict]] = []
        self.current: int | None = None
        self.fail_next: str | None = None
        #: A KiwiSpec service run with --test-frames: every result says "test".
        self.test_frames = False

    def _log(self, what, **detail):
        self.calls.append((what, detail))
        self.timeline.event("spectrograph", what, **detail)

    def _start(self, kind: str, frames: list[dict]) -> dict:
        if self.current is not None and self.jobs[self.current]["state"] == "running":
            raise RuntimeError("409 busy")
        job_id = len(self.jobs) + 1
        job = {"id": job_id, "kind": kind, "state": "running", "frames": frames, "results": []}
        self.jobs[job_id] = job
        self.current = job_id
        self.tasks[job_id] = asyncio.create_task(self._run(job))
        return dict(job)

    async def _run(self, job):
        try:
            for f in job["frames"]:
                start = datetime.now(UTC)
                ended_by, t0 = "time", time.monotonic()
                self._stopped = asyncio.Event()
                try:
                    await asyncio.wait_for(self._stopped.wait(), f.get("exptime", 0.0) * self.scale)
                    ended_by = "stop"
                except TimeoutError:
                    pass
                exposed = (time.monotonic() - t0) / self.scale if self.scale else 0.0
                await asyncio.sleep(self.readout)
                n = sum(len(j["results"]) for j in self.jobs.values()) + 1
                night = f.get("night") or "n20261031"
                job["results"].append(
                    {
                        "file": f"{night}.{f.get('object', f['kind'])}.{n:04d}.fits",
                        "kind": f["kind"],
                        "object": f.get("object", f["kind"]),
                        "telescopes": f.get("telescopes", []),
                        "dark": f["kind"] in ("bias", "dark"),
                        "exptime": f.get("exptime", 0.0) if ended_by == "time" else exposed,
                        "exptime_requested": f.get("exptime", 0.0),
                        "ended_by": ended_by,
                        "start_utc": start.isoformat(),
                        "expmeter_counts": 1000.0,
                        "target_counts": f.get("target_counts"),
                        "flux_midpoint_s": f.get("exptime", 0.0) / 2,
                        "flux_midpoint_utc": start.isoformat(),
                        "flux_midpoint_jd": 2461000.0,
                        "iodine": {"requested": f.get("iodine", "in"), "mm": 11.0, "name": "in"},
                        "warnings": [],
                        **({"test": True} if self.test_frames else {}),
                    }
                )
            if self.fail_next:
                job["state"], job["error"] = "failed", self.fail_next
            else:
                job["state"] = "done"
        except asyncio.CancelledError:
            job["state"] = "aborted"
            raise

    async def expose(self, **frame):
        self._log("expose", **frame)
        return self._start("expose", [frame])

    async def calibrate(self, frames, night=None):
        self._log("calibrate", frames=frames)
        out = []
        for f in frames:
            out += [{**f, "object": f["kind"]} for _ in range(int(f.get("n", 1)))]
        return self._start("calibrate", out)

    async def job(self, job_id, wait=0.0):
        task = self.tasks[job_id]
        if wait > 0 and not task.done():
            await asyncio.wait({task}, timeout=wait)
        return dict(self.jobs[job_id])

    async def abort(self, reason, *, timeout=None):
        self._log("abort", reason=reason)
        job = self.jobs.get(self.current) if self.current else None
        if job is not None and job["state"] == "running":
            self.tasks[job["id"]].cancel()
            await asyncio.wait({self.tasks[job["id"]]})
        return True

    async def stop(self):
        """End the exposure early, keeping the frame (KiwiSpecRemote.stop)."""
        self._log("stop")
        job = self.jobs.get(self.current) if self.current else None
        if job is None or job["state"] != "running":
            return {"stopped": False}
        self._stopped.set()
        return {"stopped": True, "job": job["id"]}

    async def status(self, refresh=False):
        job = self.jobs.get(self.current) if self.current else None
        return {"job": dict(job) if job else None}

    def science(self):
        return [d for w, d in self.calls if w == "expose"]


class FakeGuider:
    def __init__(self, timeline, scope):
        self.timeline, self.scope = timeline, scope
        self.guiding = False
        self.fail = None
        self.fail_start = None
        self.calls = []
        self.start_delay = 0.0

    def _log(self, what, **detail):
        self.calls.append(what)
        self.timeline.event(f"guider.{self.scope}", what, **detail)

    async def locate(self):
        self._log("locate")
        return (949.0, 617.0)

    async def start(self, **params):
        self._log("start", **params)
        await asyncio.sleep(self.start_delay)
        if self.fail_start:
            raise GuiderError(self.fail_start)
        self.guiding = True

    async def check(self):
        if self.fail:
            raise GuiderError(f"guider {self.scope}: failed: {self.fail}")

    async def status(self):
        return {
            "state": "guiding" if self.guiding else "idle",
            "target": [949.0, 617.0],
            "reacquisitions": 0,
            "telemetry": {"residual_rms": 0.12, "flux": 5.0e4, "frames": 40},
        }

    async def stop(self, reason="requested"):
        self._log("stop", reason=reason)
        self.guiding = False
        return True


#: How a command to a hung spectrograph server fails (MINERVA 2026-12-04).
LOST = "KiwiSpecProtocolError: led_turn_off: connection lost: [Errno 104] Connection reset by peer"


class OutageSpectrograph(FakeSpectrograph):
    """A :class:`FakeSpectrograph` behind a KiwiSpec service that can stop
    answering, as :class:`~robofast.devices.kiwispec_service.KiwiSpecRemote`
    sees it (night1123: the KiwiSpec server hung all night):

    * ``mode = "hang"``: every request runs into the client's ``timeout``
      (``wait`` + ``timeout`` for a job poll) and raises ``KiwiSpecError``;
      ``abort`` gives up after ``abort_timeout`` (False);
    * ``mode = "down"``: every request is refused at once
      (``KiwiSpecError``); ``abort`` answers False at once;
    * ``mode = "unreachable"``: the service answers but the spectrograph
      PC's server does not (its listener hung, every command reset: MINERVA
      2026-12-02/04; :meth:`lose_server`): ``expose`` and ``calibrate``
      fail (503), ``status`` answers with the reads' transport errors as
      alarms and ``server_unreachable``; ``job`` and ``abort`` answer.

    A job already running goes on (the spectrograph PC still exposes). A new
    ``expose`` while a job runs is ``KiwiSpecBusy`` (the service's 409).
    ``refused`` counts the ``expose`` requests that reached it while out."""

    def __init__(self, timeline, *, timeout: float = 10.0, abort_timeout: float = 45.0, **kw):
        super().__init__(timeline, **kw)
        self.timeout, self.abort_timeout = timeout, abort_timeout
        self.mode: str | None = None
        self.refused = 0

    async def _out(self, what: str, wait: float = 0.0) -> None:
        if self.mode == "unreachable":
            raise KiwiSpecError(f"{what}: 503 {LOST}")
        if self.mode == "hang":
            await asyncio.sleep(wait + self.timeout)
            raise KiwiSpecError(f"{what}: ReadTimeout: timed out")
        raise KiwiSpecError(f"{what}: ConnectError: connection refused")

    def _start(self, kind: str, frames: list[dict]) -> dict:
        if self.current is not None and self.jobs[self.current]["state"] == "running":
            raise KiwiSpecBusy(f"POST /{kind}: busy (job {self.current})")
        return super()._start(kind, frames)

    async def expose(self, **frame):
        if self.mode is not None:
            self.refused += 1
            self._log("expose_refused", mode=self.mode)
            await self._out("POST /expose")
        return await super().expose(**frame)

    async def calibrate(self, frames, night=None):
        if self.mode is not None:
            await self._out("POST /calibrate")
        return await super().calibrate(frames, night)

    async def job(self, job_id, wait=0.0):
        if self.mode in ("hang", "down"):
            await self._out(f"GET /jobs/{job_id}", wait)
        return await super().job(job_id, wait)

    async def status(self, refresh=False):
        if self.mode == "unreachable":
            st = await super().status(refresh)
            return {
                **st,
                "busy": None,
                "alarms": [f"stage: {LOST}", f"spec_pressure: {LOST}"],
                "server_unreachable": f"stage: {LOST}; spec_pressure: {LOST}",
            }
        if self.mode is not None:
            await self._out("GET /status")
        return await super().status(refresh)

    async def lose_server(self) -> None:
        """The spectrograph PC's server stops answering (``unreachable``):
        a job running fails, as the service's does."""
        self.mode = "unreachable"
        job = self.jobs.get(self.current) if self.current else None
        if job is not None and job["state"] == "running":
            task = self.tasks[job["id"]]
            task.cancel()
            await asyncio.wait({task})
            job["state"], job["error"] = "failed", LOST

    async def abort(self, reason, *, timeout=None):
        if self.mode in ("hang", "down"):
            self._log("abort_unanswered", reason=reason, mode=self.mode)
            if self.mode == "hang":
                await asyncio.sleep(self.abort_timeout if timeout is None else timeout)
            return False
        return await super().abort(reason, timeout=timeout)

    def running(self) -> dict | None:
        """The science job exposing now, if any (ground truth)."""
        job = self.jobs.get(self.current) if self.current else None
        if job is None or job["state"] != "running" or job["kind"] != "expose":
            return None
        return job


class CloudyGuider(FakeGuider):
    """A :class:`FakeGuider` under clouds (``set_clouds``), as the guider
    service behaves (robofast/guider/loop.py and service.py): a guiding star
    is *lost* (``check`` passes while the service re-acquires) and after
    ``fail_after`` s of that the guider is *failed* (``check`` raises);
    ``start`` under clouds waits ``acquire_timeout`` and raises (an
    acquisition timeout). Clouds that clear before ``fail_after`` bring a
    lost star back. ``reconnect`` (the recovery ladder's rung) reopens a
    camera that works. ``state()`` is the ground truth."""

    def __init__(self, timeline, scope, *, fail_after=120.0, acquire_timeout=60.0):
        super().__init__(timeline, scope)
        self.fail_after, self.acquire_timeout = fail_after, acquire_timeout
        self.clouds = False
        self._state = "idle"
        self._lost_at = 0.0
        #: When it last started guiding (None: stopped since).
        self.started_at: float | None = None
        self.reconnects = 0

    def state(self) -> str:
        if self._state == "lost" and time.monotonic() - self._lost_at >= self.fail_after:
            self._state = "failed"
        return self._state

    def set_clouds(self, on: bool) -> None:
        self.clouds = on
        state = self.state()
        if on and state == "guiding":
            self._state, self._lost_at = "lost", time.monotonic()
        elif not on and state == "lost":
            self._state = "guiding"

    @property
    def guiding(self) -> bool:  # FakeGuider's attribute, from the state
        return self.state() in ("guiding", "lost")

    @guiding.setter
    def guiding(self, value: bool) -> None:
        pass  # the state decides

    async def start(self, **params):
        self._log("start", **params)
        if self.clouds:
            self._state = "acquiring"
            await asyncio.sleep(self.acquire_timeout)
            if self._state == "acquiring":
                self._state = "idle"
            raise GuiderError(f"guider {self.scope}: not guiding after {self.acquire_timeout} s")
        self._state, self.started_at = "guiding", time.monotonic()

    async def check(self):
        state = self.state()
        if state in ("failed", "idle"):
            raise GuiderError(f"guider {self.scope}: {state}: star lost 4 times")

    async def status(self):
        return {**await super().status(), "state": self.state()}

    async def stop(self, reason="requested"):
        self._log("stop", reason=reason)
        self._state, self.started_at = "idle", None
        return True

    async def reconnect(self):
        self._log("reconnect")
        self.reconnects += 1


SEQ = dict(
    spectrum_ready_timeout=3.0,
    spectrum_check_interval=0.05,
    spectrum_poll=0.05,
    spectrum_margin=3.0,
    spectrograph_abort_wait=1.0,
)


def spectrum_target(name="rv1", count=1, exptime=0.6, **spec):
    return {
        "name": name,
        "kind": "spectrum",
        "exptime": exptime,
        "count": count,
        "ra_hours": TARGET["ra_hours"],
        "dec_deg": TARGET["dec_deg"],
        "spectrum": {"feed": ["t1", "t2"], "target": TARGET, **spec},
    }


def rv_rig(make_rig, tmp_path, plan, *, seq=None, **kw):
    rig = make_rig(telescopes=2, plan=plan, seq={**SEQ, **(seq or {})}, **kw)
    s = rig.sequencer
    rig.spec = s.spectrograph = FakeSpectrograph(rig.timeline)
    s.spectra = SpectrumRecorder(tmp_path, "minerva", MTHOPKINS, "kiwispec")
    rig.guiders = []
    for name in ("t1", "t2"):
        g = FakeGuider(rig.timeline, name)
        s.units[name].guider = g
        rig.guiders.append(g)
    return rig


async def run_to_end(rig, timeout=20.0):
    await rig.start()
    await rig.until_over(timeout)


def events(rig, what):
    return rig.timeline.events(what, "seq")


# -- the barycentric correction ---------------------------------------------------------


def test_barycentric_correction_matches_the_astropy_documented_value():
    # astropy's documented example (SkyCoord.radial_velocity_correction):
    # Keck, 2016-06-04 00:00 UTC, RA 4.88375 deg, Dec 35.0436389 deg ->
    # 20.077135 km/s barycentric (docs: agrees with barycorr, Wright &
    # Eastman 2014, to a few m/s).
    keck = Site(19.8283, -155.4783, 4160.0)
    target = {"ra_hours": 4.88375 / 15.0, "dec_deg": 35.0436389}
    out = barycentric(target, keck, datetime(2016, 6, 4, tzinfo=UTC))
    assert out["barycentric_correction"] == pytest.approx(20077.135, abs=0.5)
    # BJD_TDB = JD_UTC + (TDB - UTC: 32.184 s + 36 leap seconds, +-2 ms) +
    # the light travel time (|t| < 8.4 min).
    jd_utc = 2457543.5
    assert out["jd_utc"] == pytest.approx(jd_utc, abs=1e-9)
    assert abs(out["light_travel_time_s"]) < 500.0
    tdb_minus_utc = (out["bjd_tdb"] - jd_utc) * 86400.0 - out["light_travel_time_s"]
    assert tdb_minus_utc == pytest.approx(68.184, abs=0.003)
    assert out["bjd_tdb"] == pytest.approx(2457543.4978169, abs=2e-7)


def test_barycentric_light_travel_time_is_the_romer_delay():
    """The light travel time against an independent calculation: the
    Earth's barycentric position projected on the target direction."""
    import astropy.units as u
    from astropy.constants import c
    from astropy.coordinates import SkyCoord, get_body_barycentric
    from astropy.time import Time

    when = datetime(2026, 11, 15, 6, 0, tzinfo=UTC)
    out = barycentric(TARGET | {"pm_ra": None}, MTHOPKINS, when)
    t = Time(when)
    n = SkyCoord(ra=TARGET["ra_hours"] * 15 * u.deg, dec=TARGET["dec_deg"] * u.deg).cartesian
    earth = get_body_barycentric("earth", t)
    romer = (earth.dot(n) / c).to_value(u.s)
    # The observatory is ~21 ms of light from the geocentre.
    assert out["light_travel_time_s"] == pytest.approx(romer, abs=0.025)


def test_proper_motion_moves_the_target():
    barnard = {"ra_hours": 17.963472, "dec_deg": 4.693391, "pm_ra": -798.58, "pm_dec": 10328.12}
    ra, dec = propagate(barnard, datetime(2026, 1, 1, tzinfo=UTC))
    years = 26.0
    assert dec - barnard["dec_deg"] == pytest.approx(10328.12 * years / 3.6e6, rel=1e-3)
    assert (ra - barnard["ra_hours"]) * 15 < 0
    assert propagate({"ra_hours": 1.0, "dec_deg": 2.0}, datetime.now(UTC)) == (1.0, 2.0)


def test_spectrum_astrometry_for_the_header():
    """What the sequencer sends the spectrograph as each feeding telescope's
    ``targets`` (kiwispec_service, "The header")."""
    from robofast.plan import Observation
    from robofast.sequencer import _spec_astrometry

    obs = Observation("x", ra_hours=2.0, dec_deg=10.0)
    full = {
        "ra_hours": 23.99,
        "dec_deg": -5.0,
        "pm_ra": 1.0,
        "pm_dec": -2.0,
        "epoch": 2016.0,
        "parallax": 10.0,
        "rv": 3.5,
        "name": "star",
    }
    assert _spec_astrometry(full, obs) == {
        "ra": pytest.approx(359.85),
        "dec": -5.0,
        "pm_ra": 1.0,
        "pm_dec": -2.0,
        "epoch": 2016.0,
        "parallax": 10.0,
        "rv": 3.5,
    }
    # No plan target: the observation's coordinates; epoch J2000.
    assert _spec_astrometry(None, obs) == {"ra": 30.0, "dec": 10.0, "epoch": 2000.0}
    # Nothing known: nothing sent (the header says UNKNOWN).
    assert _spec_astrometry({"pm_ra": None}, Observation("y")) == {}


def test_sidecars_are_never_overwritten(tmp_path):
    rec = SpectrumRecorder(tmp_path, "minerva", MTHOPKINS, "kiwispec")
    r = {
        "file": "n20261115.HD10700.0001.fits",
        "kind": "thar",
        "start_utc": "2026-11-16T03:00:00+00:00",
    }
    a, b = rec.write(r), rec.write(r)
    assert str(a) == "minerva/kiwispec/n20261115/n20261115.HD10700.0001.fits.json"
    assert str(b).endswith(".0001.fits.1.json")
    index = tmp_path / "minerva/kiwispec/n20261115/n20261115.kiwispec.spectra.jsonl"
    assert len(index.read_text().splitlines()) == 2


# -- spectra in the sequencer -------------------------------------------------------------


async def test_two_telescopes_feed_one_spectrum(make_rig, tmp_path):
    params = {"iodine": "out", "target_counts": 5e5}
    plan = StaticPlan([spectrum_target(params=params)], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan)
    await run_to_end(rig)
    [frame] = rig.spec.science()
    assert sorted(frame["telescopes"]) == ["t1", "t2"]
    assert frame["iodine"] == "out" and frame["target_counts"] == 5e5
    assert frame["object"] == "rv1"
    # The target's catalogue astrometry for every feeding telescope's
    # TARGRAn/TARGDECn/PMRAn header keywords (degrees, mas/yr; epoch J2000).
    want = {"ra": TARGET["ra_hours"] * 15, "dec": TARGET["dec_deg"], "pm_ra": -1729.7}
    assert frame["targets"] == {t: {**want, "epoch": 2000.0} for t in ("t1", "t2")}
    # The per-telescope snapshot for the legacy header (OBJECTn, FAUSTATn,
    # TELRAn...): taken read-only, the object verbatim, the guider's state.
    snaps = frame["header"]["telescopes"]
    assert sorted(snaps) == ["t1", "t2"]
    for snap in snaps.values():
        assert snap["object"] == "rv1" and snap["guide_state"] == "guiding"
    # Never without guiding: both were guiding before it started.
    start = rig.timeline.events("expose", "spectrograph")[0].t
    for name in ("t1", "t2"):
        guiding = [e for e in events(rig, "guiding") if e.detail["telescope"] == name]
        assert guiding and guiding[0].t < start
        assert rig.timeline.events("locate", f"guider.{name}")[0].t < guiding[0].t
    # One leader reported the spectrum; the member reported its part.
    outcomes = sorted(plan.history)
    assert [o[2] for o in outcomes] == ["complete", "complete"]
    assert sorted(o[3] for o in outcomes) == [0, 1]
    # The sidecar.
    [rec] = rig.sequencer.spectrum_records
    assert rec["telescopes"] == ["t1", "t2"] and rec["telescopes_end"] == ["t1", "t2"]
    assert set(rec["guide"]) == {"t1", "t2"}
    assert rec["guide"]["t1"]["telemetry"]["residual_rms"] == 0.12
    assert rec["barycentric"]["midpoint_source"] == "expmeter"
    assert abs(rec["barycentric"]["barycentric_correction"]) < 31000
    assert rec["target"]["pm_ra"] == -1729.7
    files = list(tmp_path.glob("minerva/kiwispec/n*/*.fits.json"))
    assert len(files) == 1
    on_disk = json.loads(files[0].read_text())
    assert on_disk["barycentric"]["bjd_tdb"] == rec["barycentric"]["bjd_tdb"]
    leader = next(o for o in plan.history if o[3] == 1)[0]
    assert [f for t, _, f in plan.files if t == leader] == [[str(files[0].relative_to(tmp_path))]]


async def test_a_telescope_dropped_while_the_header_is_read_is_not_in_the_feed(make_rig, tmp_path):
    """The e2e RV night of 2026-12-10 (this PR's first run): an operator
    parked t2 while the sequencer read the telescopes for the spectrum's
    header, and the spectrum started with t2 in its feed, unguided. The
    feed is fixed after the header is read: a telescope that dropped out
    meanwhile is not fed, and the header marks it dropped (FAUSTAT FAILED)."""
    plan = StaticPlan([spectrum_target()], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan)
    s = rig.sequencer
    read = s._spectrum_header

    async def read_then_drop(session, feeding, name):
        out = await read(session, feeding, name)
        if "t2" in feeding and not session.started:
            session.drop("t2", "operator park")
        return out

    s._spectrum_header = read_then_drop
    await run_to_end(rig)
    frame = rig.spec.science()[0]
    assert frame["telescopes"] == ["t1"]
    assert sorted(frame["targets"]) == ["t1"]
    assert frame["header"]["telescopes"]["t2"] == {"guide_state": "dropped"}
    assert frame["header"]["telescopes"]["t1"]["guide_state"] == "guiding"


async def test_a_spectrum_after_imaging_goes_back_to_the_spectrum_port(make_rig, tmp_path):
    """MINERVA on-sky prep 2026-12-06 (mixed imaging and spectra on T1): an
    imaging visit leaves the M3 on the imager port; the next spectrum, which
    names no port, must select the telescope's ``spectrum_port`` (the FAU:
    guide camera and fiber) before its slew, on the leader and the member."""
    plan = StaticPlan(
        [
            {"name": "img", "exptime": 0.1, "count": 1, "port": "1", "telescopes": ["t1"]},
            spectrum_target(),
        ],
        ["t1", "t2"],
    )
    rig = rv_rig(make_rig, tmp_path, plan, port_action="SelectPort")
    for unit in rig.sequencer.units.values():
        unit.spectrum_port = "2"
    await run_to_end(rig)
    [frame] = rig.spec.science()
    assert sorted(frame["telescopes"]) == ["t1", "t2"]
    assert [t.port for t in rig.tels] == ["2", "2"]
    start = rig.timeline.events("expose", "spectrograph")[0].t
    for name in ("t1", "t2"):
        mine = [e for e in events(rig, "port_selected") if e.detail["telescope"] == name]
        on_target = [e for e in events(rig, "on_target") if e.detail["telescope"] == name]
        want = ["1", "2"] if name == "t1" else ["2"]
        assert [e.detail["port"] for e in mine] == want
        # The spectrum's port before the spectrum's slew, and before it exposes.
        assert mine[-1].t < on_target[-1].t < start


async def test_selecting_the_fiber_port_stops_its_rotator_derotating(make_rig, tmp_path):
    """Only the imaging port derotates (legacy cdk700.acquireTarget; JDE
    2026-12-21). PWI2 turns derotation back on when it restarts, so every
    selection of the fiber port stops it again (n20261220: T4's FAU rotator
    drifted 0 -> 38 deg and its acquisitions failed); the imaging port is
    left alone."""
    plan = StaticPlan(
        [
            {"name": "img", "exptime": 0.1, "count": 1, "port": "1", "telescopes": ["t1"]},
            spectrum_target(),
            spectrum_target(name="second"),
        ],
        ["t1", "t2"],
    )
    rig = rv_rig(make_rig, tmp_path, plan, port_action="SelectPort")
    for unit in rig.sequencer.units.values():
        unit.spectrum_port = "2"
    for t in rig.tels:  # as after a PWI2 restart: derotation on
        t.derotating = {"1": True, "2": True}
    await run_to_end(rig)
    assert len(rig.spec.science()) == 2
    stopped = events(rig, "fau_derotate_stopped")
    for name, t in zip(("t1", "t2"), rig.tels, strict=True):
        assert t.derotating == {"1": True, "2": False}  # the imaging port keeps derotating
        fiber = [
            e
            for e in events(rig, "port_selected")
            if e.detail["telescope"] == name and e.detail["port"] == "2"
        ]
        mine = [e for e in stopped if e.detail["telescope"] == name]
        # Every fiber-port selection, so a restart between spectra is undone.
        assert len(fiber) == len(mine) == len(t.derotate_stops) >= 2
        on_target = [e for e in events(rig, "on_target") if e.detail["telescope"] == name]
        assert mine[0].t < on_target[-1].t
    assert all(e.detail["port"] == "2" and e.detail["verified"] is True for e in stopped)


async def test_a_fiber_rotator_that_will_not_stop_derotating_is_a_warning(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target()], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan, port_action="SelectPort")
    for unit in rig.sequencer.units.values():
        unit.spectrum_port = "2"
    rig.tels[0].derotate_error = "DriverError: rotator2 still derotating"
    await run_to_end(rig)
    [frame] = rig.spec.science()
    assert sorted(frame["telescopes"]) == ["t1", "t2"]  # the spectrum goes on
    [failed] = events(rig, "fau_derotate_failed")
    assert failed.detail["telescope"] == "t1" and "still derotating" in failed.detail["error"]
    assert failed.detail["level"] == "warning"


async def test_without_a_spectrum_port_a_spectrum_leaves_the_m3_alone(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target()], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan, port_action="SelectPort")
    await run_to_end(rig)
    assert rig.spec.science()
    assert not events(rig, "port_selected")
    assert [t.port for t in rig.tels] == [None, None]


async def test_a_member_failing_mid_exposure_does_not_kill_the_spectrum(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target(exptime=1.5)], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan)
    await rig.start()
    await wait_until(lambda: rig.spec.science(), 10, what="spectrum started")
    leader = events(rig, "spectrum_session")[0].detail["telescope"]
    member = "t2" if leader == "t1" else "t1"
    rig.guiders[int(member[1]) - 1].fail = "star lost 4 times"
    await rig.until_over(20)
    [rec] = rig.sequencer.spectrum_records
    assert rec["telescopes"] == ["t1", "t2"] and rec["telescopes_end"] == [leader]
    assert "star lost" in rec["dropped"][member]
    assert not [w for w, _ in rig.spec.calls if w == "abort" and _.get("reason") != "cleanup #1"]
    errors = [e.detail for e in events(rig, "telescope_error")]
    assert errors and errors[0]["telescope"] == member
    assert (leader, "rv1", "complete", 1) in plan.history


async def test_regression_20261215_a_guider_failing_mid_spectrum_is_restarted(make_rig, tmp_path):
    """MINERVA T4, 2026-12-15: a guider that gave up mid-spectrum ("star
    lost 4 times") dropped its telescope. It is started again on the same
    target, the telescope stays in the feed meanwhile (as during its
    guider's own re-acquisition), and the record counts the restart."""
    plan = StaticPlan([spectrum_target(exptime=1.5)], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan)
    await rig.start()
    await wait_until(lambda: rig.spec.science(), 10, what="spectrum started")
    leader = events(rig, "spectrum_session")[0].detail["telescope"]
    member = "t2" if leader == "t1" else "t1"
    g = rig.guiders[int(member[1]) - 1]
    real_start = g.start

    async def start(**params):
        g.fail = None  # the restart finds the star again
        await real_start(**params)

    g.start = start
    g.fail = "star lost 4 times"
    await rig.until_over(20)
    [rec] = rig.sequencer.spectrum_records
    assert rec["telescopes"] == rec["telescopes_end"] == ["t1", "t2"]
    assert not rec["dropped"] and rec["guide_restarts"] == {member: 1}
    [e] = events(rig, "guide_restarted")
    assert e.detail["telescope"] == member and e.detail["spectrum"] == "rv1"
    assert not events(rig, "telescope_error") and not events(rig, "spectrum_dropped")
    assert (leader, "rv1", "complete", 1) in plan.history


async def test_a_spectrum_does_not_expose_while_every_telescope_restarts_its_guider(
    make_rig, tmp_path
):
    """A restarting telescope stays in the feed but does not guide it: when
    every telescope of the feed is restarting, the exposure ends as when
    the whole feed drops out (aborted here: short of spectrum_keep_after)."""
    plan = StaticPlan([spectrum_target(exptime=6.0)], ["t1", "t2"])
    seq = dict(max_consecutive_errors=1, spectrum_keep_after=30.0)
    rig = rv_rig(make_rig, tmp_path, plan, seq=seq)
    await rig.start()
    await wait_until(lambda: rig.spec.science(), 10, what="spectrum started")
    for g in rig.guiders:
        g.start_delay = 30.0  # the acquisitions take long (clouds)
        g.fail = "star lost 4 times"
    await wait_until(lambda: rig.spec.jobs[1]["state"] == "aborted", 5, what="exposure aborted")
    assert {e.detail["telescope"] for e in events(rig, "guide_lost")} == {"t1", "t2"}
    assert not events(rig, "guide_restarted")


async def test_the_leader_failing_mid_exposure_keeps_the_spectrum(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target(exptime=1.5)], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan, seq=dict(max_consecutive_errors=1))
    await rig.start()
    await wait_until(lambda: rig.spec.science(), 10, what="spectrum started")
    leader = events(rig, "spectrum_session")[0].detail["telescope"]
    member = "t2" if leader == "t1" else "t1"
    i = int(leader[1]) - 1
    rig.guiders[i].fail = "star lost"
    # The dropped leader is made safe at once, while the spectrum goes on.
    await wait_until(lambda: rig.parked(i), 5, what="leader parked")
    assert rig.spec.jobs[1]["state"] == "running"
    await rig.until_over(20)
    [rec] = rig.sequencer.spectrum_records
    assert rec["telescopes_end"] == [member] and leader in rec["dropped"]
    # Reported complete, then the leader's error handled (it sits out).
    assert (leader, "rv1", "complete", 1) in plan.history
    assert rig.sequencer.units[leader].sitting_out


async def test_every_telescope_failing_aborts_the_spectrum(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target(exptime=3.0)], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan, seq=dict(max_consecutive_errors=1))
    await rig.start()
    await wait_until(lambda: rig.spec.science(), 10, what="spectrum started")
    for g in rig.guiders:
        g.fail = "clouds"
    await rig.until_over(20)
    assert rig.spec.jobs[1]["state"] == "aborted"
    aborts = [d for w, d in rig.spec.calls if w == "abort"]
    assert aborts and "dropped out" in aborts[0]["reason"]
    assert not rig.sequencer.spectrum_records
    assert all(u.sitting_out for u in rig.sequencer.units.values())


async def test_regression_20261213_a_lost_feed_stops_and_keeps_the_exposure(make_rig, tmp_path):
    """n20261213 12:01 UTC: both telescopes lost HIP57361 in wind 17 min
    into a 30 min exposure, and the sequencer aborted it, throwing the
    photons away. Past spectrum_keep_after it is stopped and kept; the
    observation still fails."""
    plan = StaticPlan([spectrum_target(exptime=6.0)], ["t1", "t2"])
    seq = dict(max_consecutive_errors=1, spectrum_keep_after=0.5)
    rig = rv_rig(make_rig, tmp_path, plan, seq=seq)
    await rig.start()
    await wait_until(lambda: rig.spec.science(), 10, what="spectrum started")
    await asyncio.sleep(1.0)
    for g in rig.guiders:
        g.fail = "wind"
    await rig.until_over(20)
    job = rig.spec.jobs[1]
    assert job["state"] == "done" and job["results"][0]["ended_by"] == "stop"
    assert 0.5 < job["results"][0]["exptime"] < 6.0
    assert not [d for w, d in rig.spec.calls if w == "abort"]
    [e] = events(rig, "spectrum_feed_lost_stop")
    assert e.detail["exposed"] >= 0.5 and set(e.detail["dropped"]) == {"t1", "t2"}
    [rec] = rig.sequencer.spectrum_records
    assert rec["feed_lost_kept"] and rec["telescopes_end"] == []
    assert list(tmp_path.glob("minerva/kiwispec/n*/*.fits.json"))
    # Not the spectrum asked for: the leader's report is a failure.
    assert [o[2] for o in plan.history if o[3] == 0 and o[2] != "complete"]
    assert not [o for o in plan.history if o[2] == "complete" and o[3] == 1]


async def test_a_feed_lost_early_still_aborts_the_exposure(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target(exptime=6.0)], ["t1", "t2"])
    seq = dict(max_consecutive_errors=1, spectrum_keep_after=30.0)
    rig = rv_rig(make_rig, tmp_path, plan, seq=seq)
    await rig.start()
    await wait_until(lambda: rig.spec.science(), 10, what="spectrum started")
    for g in rig.guiders:
        g.fail = "clouds"
    await rig.until_over(20)
    assert rig.spec.jobs[1]["state"] == "aborted"
    assert not [d for w, d in rig.spec.calls if w == "stop"]
    assert not events(rig, "spectrum_feed_lost_stop")


def _guider_blip(g: FakeGuider, until: list[float]) -> None:
    """``g.check`` fails transiently (as GuiderRemote after its status reads
    time out) while ``time.monotonic() < until[0]``."""
    from robofast.guider.service import GuiderTimeout

    check = g.check

    async def blip():
        if time.monotonic() < until[0]:
            try:
                raise GuiderTimeout("guider GET /status: ReadTimeout: ")
            except GuiderTimeout as exc:
                raise GuiderError(f"guider {g.scope}: status unanswered 3 times") from exc
        await check()

    g.check = blip


def _blip_everything(rig, seconds: float) -> list[float]:
    """Every telescope's mount and guider stop answering for ``seconds``
    (MINERVA 2026-12-11 04:54 MST: a network blip)."""
    until = [time.monotonic() + seconds]
    for tel, g in zip(rig.tels, rig.guiders, strict=True):
        tel.hang()
        _guider_blip(g, until)

    async def unhang():
        await asyncio.sleep(seconds)
        for tel in rig.tels:
            tel.unhang()

    rig.blip_task = asyncio.create_task(unhang())
    return until


async def test_a_blip_shorter_than_the_spectrum_grace_drops_nobody(make_rig, tmp_path):
    """MINERVA 2026-12-11 04:54 MST: a ~30 s network blip; one Tracking read
    that timed out (a PWI server's 0x502) dropped T1, and with every
    telescope dropped the spectrum was aborted. A transient check failure is
    now ridden through for ``spectrum_grace``."""
    plan = StaticPlan([spectrum_target(exptime=30.0)], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan, seq=dict(spectrum_grace=10.0, spectrum_margin=30.0))
    await rig.start()
    await wait_until(lambda: rig.spec.science(), 10, what="spectrum started")
    await asyncio.sleep(3.0)
    _blip_everything(rig, 6.0)
    await asyncio.wait_for(asyncio.shield(rig.tasks[-1]), 120)
    assert not events(rig, "spectrum_dropped")
    [rec] = rig.sequencer.spectrum_records
    assert rec["telescopes_end"] == ["t1", "t2"] and not rec.get("dropped")
    assert rig.spec.jobs[1]["state"] == "done"
    assert {e.detail["telescope"] for e in events(rig, "spectrum_blip")} == {"t1", "t2"}
    assert {e.detail["telescope"] for e in events(rig, "spectrum_blip_over")} == {"t1", "t2"}


async def test_a_blip_longer_than_the_spectrum_grace_drops_the_feed(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target(exptime=60.0)], ["t1", "t2"])
    rig = rv_rig(
        make_rig,
        tmp_path,
        plan,
        seq=dict(spectrum_grace=5.0, spectrum_margin=30.0, max_consecutive_errors=1),
    )
    await rig.start()
    await wait_until(lambda: rig.spec.science(), 10, what="spectrum started")
    t0 = time.monotonic()
    _blip_everything(rig, 1e6)
    await wait_until(lambda: len(events(rig, "spectrum_dropped")) == 2, 30, what="both dropped")
    # Dropped once the grace ran out (plus a check and a read timeout), not before.
    for e in events(rig, "spectrum_dropped"):
        assert 5.0 <= e.t - t0 <= 5.0 + 2.0, e
    await wait_until(lambda: rig.spec.jobs[1]["state"] == "aborted", 10, what="aborted")
    aborts = [d for w, d in rig.spec.calls if w == "abort"]
    assert aborts and "dropped out" in aborts[0]["reason"]
    rig.blip_task.cancel()


async def test_a_mount_that_stops_tracking_drops_at_once(make_rig, tmp_path):
    """A definite failure (the read answers: not tracking) is not ridden
    through."""
    plan = StaticPlan([spectrum_target(exptime=30.0)], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan, seq=dict(spectrum_grace=60.0))
    await rig.start()
    await wait_until(lambda: rig.spec.science(), 10, what="spectrum started")
    leader = events(rig, "spectrum_session")[0].detail["telescope"]
    member = "t2" if leader == "t1" else "t1"
    t0 = time.monotonic()
    rig.tels[int(member[1]) - 1]._tracking = False
    await wait_until(lambda: events(rig, "spectrum_dropped"), 5, what="dropped")
    [e] = events(rig, "spectrum_dropped")
    assert e.detail["telescope"] == member and "stopped tracking" in e.detail["error"]
    assert e.t - t0 < 1.0
    assert not events(rig, "spectrum_blip")


async def test_the_spectrum_starts_without_a_member_that_never_comes(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target()], ["t1", "t2"])
    rig = rv_rig(
        make_rig, tmp_path, plan, seq=dict(spectrum_ready_timeout=0.8, spectrum_partner_wait=0)
    )
    # t2 is slow to acquire: it misses the start and does not join late.
    rig.guiders[1].start_delay = 2.0
    rig.sequencer.units["t1"].guider.start_delay = 0.0
    await run_to_end(rig)
    [frame] = rig.spec.science()
    assert frame["telescopes"] == ["t1"]
    timeout = events(rig, "spectrum_feed_timeout")
    assert timeout and timeout[0].detail["missing"] == ["t2"]
    # A static plan names no leader: t2 finds it already taken.
    late = events(rig, "spectrum_missed") + events(rig, "spectrum_already_taken")
    assert [e.detail["telescope"] for e in late] == ["t2"]


# -- a slow or failed feed partner (MINERVA n20261213) ------------------------------------


async def test_regression_20261213_the_leader_waits_for_a_member_still_preparing(
    make_rig, tmp_path
):
    """HIP25119, HIP9724: one telescope's autofocus ran past the 5 min feed
    wait and the spectrum had one telescope's light. A member still
    preparing the spectrum is waited for (spectrum_partner_wait)."""
    plan = StaticPlan([spectrum_target()], ["t1", "t2"])
    seq = dict(spectrum_ready_timeout=0.8, spectrum_partner_wait=10.0)
    rig = rv_rig(make_rig, tmp_path, plan, seq=seq)
    rig.guiders[1].start_delay = 2.0  # t2's long autofocus
    await run_to_end(rig)
    [frame] = rig.spec.science()
    assert sorted(frame["telescopes"]) == ["t1", "t2"]
    assert not events(rig, "spectrum_feed_timeout")
    assert not events(rig, "spectrum_missed")


async def test_regression_20261213_a_member_waits_for_a_leader_still_preparing(make_rig, tmp_path):
    """HIP111802: T2 (a member) was guiding while T1 (the leader) was in a
    13 min autofocus; T2 left after 5 min, T1 then waited for it in vain
    and exposed alone while T2 sat idle."""
    plan = StaticPlan([spectrum_target(leader="t1")], ["t1", "t2"])
    seq = dict(spectrum_ready_timeout=0.8, spectrum_partner_wait=10.0)
    rig = rv_rig(make_rig, tmp_path, plan, seq=seq)
    rig.guiders[0].start_delay = 2.0  # the leader's long autofocus
    await run_to_end(rig)
    [frame] = rig.spec.science()
    assert sorted(frame["telescopes"]) == ["t1", "t2"]
    assert not events(rig, "spectrum_missed")
    assert events(rig, "spectrum_session")[0].detail["telescope"] == "t1"


async def test_regression_20261213_the_leader_does_not_wait_for_a_member_that_failed(
    make_rig, tmp_path
):
    """HIP21482: T2's autofocus sweep failed and T1 still waited out its
    feed timeout. A member whose observation has ended is not waited for."""
    plan = StaticPlan([spectrum_target(leader="t1")], ["t1", "t2"])
    seq = dict(spectrum_ready_timeout=4.0, spectrum_partner_wait=10.0)
    rig = rv_rig(make_rig, tmp_path, plan, seq=seq)
    rig.guiders[1].start_delay = 0.3
    rig.guiders[1].fail_start = "no star"
    await rig.start()
    await wait_until(lambda: rig.spec.science(), 10, what="spectrum started")
    [frame] = rig.spec.science()
    assert frame["telescopes"] == ["t1"]
    ready = events(rig, "spectrum_session")[0].t
    start = rig.timeline.events("expose", "spectrograph")[0].t
    assert start - ready < 2.0  # not the 4 s ready timeout


async def test_regression_20261213_a_member_does_not_wait_for_a_leader_that_failed(
    make_rig, tmp_path
):
    """HIP63253: T1 (the leader) failed to acquire; T2, guiding, waited out
    its feed timeout. A member leaves at once when the leader's observation
    has ended without the spectrum."""
    plan = StaticPlan([spectrum_target(leader="t1")], ["t1", "t2"])
    seq = dict(spectrum_ready_timeout=4.0, spectrum_partner_wait=10.0)
    rig = rv_rig(make_rig, tmp_path, plan, seq=seq)
    rig.guiders[0].start_delay = 0.5
    rig.guiders[0].fail_start = "acquisition timed out"
    await rig.start()
    await wait_until(lambda: events(rig, "spectrum_missed"), 10, what="member left")
    [e] = events(rig, "spectrum_missed")
    assert e.detail == {**e.detail, "telescope": "t2", "why": "leader_failed"}
    failed = next(iter(rig.timeline.events("start", "guider.t1"))).t + 0.5
    assert e.t - failed < 2.0  # not the 4 s ready timeout


async def test_lease_revoked_mid_spectrum_aborts_it_before_parking(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target(exptime=30.0)], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan)
    await rig.start()
    await wait_until(lambda: rig.spec.science(), 10, what="spectrum started")
    rig.weather.set_safe(False)
    await wait_until(lambda: rig.timeline.events("lease_released"), 10)
    assert rig.spec.jobs[1]["state"] == "aborted"
    abort = rig.timeline.events("abort", "spectrograph")[0].t
    parks = [
        e
        for name in ("t1", "t2")
        for e in rig.timeline.commands(f"{name}.telescope", outcome="sent")
        if e.what == "Park"
    ]
    stops = [e for g in ("t1", "t2") for e in rig.timeline.events("stop", f"guider.{g}")]
    assert parks and abort < min(p.t for p in parks)
    assert max(s.t for s in stops if s.t < min(p.t for p in parks)) < min(p.t for p in parks)
    report = rig.sequencer.cleanups[-1]
    assert report.spectrograph_aborted is True and report.all_parked
    assert ("rv1" in {o[1] for o in plan.history}) and "interrupted" in {o[2] for o in plan.history}
    assert not rig.sequencer.spectrum_records


async def test_spectrograph_calibrations_take_no_lease(make_rig, tmp_path):
    # MINERVA's (KiwiSpec is iodine only): biases and darks.
    frames = [
        {"kind": "bias", "exptime": 0, "n": 2},
        {"kind": "dark", "exptime": 0.1, "n": 1},
    ]
    plan = CalibrationPlan(["t1", "t2"], biases=1, spectrograph=frames)
    rig = rv_rig(make_rig, tmp_path, plan)
    await run_to_end(rig)
    assert not rig.timeline.events("lease_granted")
    assert rig.dome_closed()
    [(_, call)] = [c for c in rig.spec.calls if c[0] == "calibrate"]
    assert call["frames"] == frames
    kinds = [r["kind"] for r in rig.sequencer.spectrum_records]
    assert kinds == ["bias", "bias", "dark"]
    assert [r["dark"] for r in rig.sequencer.spectrum_records] == [True, True, True]
    assert ("t1", "spectrograph calibration", "complete", 3) in plan.history
    assert len(list(tmp_path.glob("minerva/kiwispec/n*/*.json"))) == 3


def test_observation_validation():
    with pytest.raises(ValueError, match="needs light"):
        Observation("x", kind="spectrum", light=False)
    with pytest.raises(ValueError, match="no calibration frames"):
        Observation("x", kind="spectrograph_calibration", light=False)
    obs = Observation("x", kind="spectrum")
    assert obs.guide and obs.spectrum == {"id": "x", "feed": []}


# -- the request model and the dispatch scheduler -------------------------------------


def _rv_group(gid, ha=-1.0, *, priority=2.0, telescopes=("t1", "t2"), filter=None, **extra):
    """A SPECTRUM group in the OCS shape; ``extra``: the instrument config's
    extra_params (iodine, target_counts)."""
    from .test_dispatch import group, ic

    one = ic(600, 1, filter=filter)
    if extra:
        one["extra_params"] = extra
    g = group(gid, ha, priority=priority, ics=[one], telescopes=list(telescopes))
    cfg = g["requests"][0]["configurations"][0]
    cfg["type"] = "SPECTRUM"
    del cfg["instrument_type"]
    cfg["target"].update(
        proper_motion_ra=-1729.7, proper_motion_dec=855.3, epoch=2000.0, parallax=273.8
    )
    return g


def _limits():
    both = ["imager", "spectrograph"]
    return {"t1": tlimits(instruments=both), "t2": tlimits(instruments=both)}


#: MINERVA's: its spectrograph is KiwiSpec.
KIWISPEC = {"spectrograph": {"type": "kiwispec"}}


def test_spectrum_configurations_validate_and_round_trip():
    from robofast.request_model import RequestGroup

    g = RequestGroup.from_dict(_rv_group("rv", iodine=True, target_counts=2e6))
    c = g.requests[0].configurations[0]
    # No instrument_type: whichever of a telescope's instruments takes a SPECTRUM.
    assert (c.type, c.instrument, c.guide) == ("SPECTRUM", None, True)
    assert c.instrument_configs[0].params["iodine"] is True and c.target.parallax == 273.8
    assert RequestGroup.from_dict(g.to_dict()).to_dict() == g.to_dict()
    bad = _rv_group("x", filter="V")
    with pytest.raises(ValueError, match="no filter or port"):
        RequestGroup.from_dict(bad)
    imaging = _rv_group("y")
    imaging["requests"][0]["configurations"][0]["type"] = "EXPOSE"
    imaging["requests"][0]["configurations"][0]["instrument_configs"][0]["extra_params"] = {
        "iodine": True
    }
    with pytest.raises(ValueError, match="for SPECTRUM"):
        RequestGroup.from_dict(imaging)


async def test_dispatch_reserves_the_feed_and_only_the_leader_counts(tmp_path):
    from robofast.plan_record import PlanRecord, read_record, replay
    from robofast.request_model import Status

    from .test_dispatch import NIGHT, Clock, make

    clock = Clock()
    rec = PlanRecord(tmp_path, rule=NightRule(longitude=MTHOPKINS.longitude))
    # An idle member is woken (preempt "next": nothing is interrupted).
    d0 = make([_rv_group("rv")], limits=_limits(), instruments=KIWISPEC)
    woken = []
    d0.set_preempt_callback(lambda t, p, r: woken.append((t, p)) or True)
    d0._idle.add("t2")
    await d0.next_observation("t1")
    assert woken == [("t2", "next")]

    d = make(
        [_rv_group("rv", iodine=False)],
        clock=clock,
        limits=_limits(),
        instruments=KIWISPEC,
        record=rec,
    )
    lead = await d.next_observation("t1")
    assert lead.kind == "spectrum" and lead.spectrum["feed"] == ["t1", "t2"]
    assert lead.spectrum["leader"] == "t1" and lead.spectrum["params"] == {"iodine": "out"}
    assert lead.spectrum["target"]["pm_dec"] == 855.3
    member = await d.next_observation("t2")
    assert member.spectrum["id"] == lead.spectrum["id"] and member.spectrum["leader"] == "t1"
    assert d.current()["t2"]["leader"] == "t1"
    # The member's report changes nothing; the leader's completes it.
    d.report("t2", member, "failed", 0)
    assert d.status("rv-c") == Status.PENDING
    clock.advance(700)
    d.report("t1", lead, "complete", 1)
    assert d.status("rv-c") == Status.COMPLETED
    assert "t2" not in d._members
    # The record replays, joins included.
    entries = read_record(next(tmp_path.glob("*.jsonl")))
    assert [e["kind"] for e in entries if e["kind"] != "snapshot"][:2] == ["decision", "join"]
    result = await replay(entries)
    assert result.ok, result.mismatches
    assert NIGHT  # (the fixed clock's night)


async def test_regression_20261213_a_member_is_rechecked_when_it_joins():
    """n20261213 13:21 UTC: T1 was reserved to feed T2's HIP35191 at sun
    -12.3 deg and joined at -11.3 deg, past max_sun_alt -12, unchecked. A
    reserved member is checked again when it asks: here the target has set
    below its altitude limit meanwhile, so it does not join."""
    from .test_dispatch import NIGHT, Clock, alt_now, make

    # A setting target at ~35 deg: t2's limit is 30, t1's 21.
    ha = next(h / 10 for h in range(10, 60) if alt_now(_rv_group("x", ha=h / 10)) < 35.0)
    g = _rv_group("rv", ha=ha)
    assert 30.0 < alt_now(g) < 35.0
    limits = {
        "t1": tlimits(instruments=["imager", "spectrograph"]),
        "t2": tlimits(instruments=["imager", "spectrograph"], min_alt=30.0),
    }
    clock = Clock()
    d = make([g], clock=clock, limits=limits, instruments=KIWISPEC)
    lead = await d.next_observation("t1")
    assert lead.spectrum["feed"] == ["t1", "t2"]
    clock.advance(3600)  # t2 asks late: the target is below 30 deg now
    assert alt_now(g, NIGHT + timedelta(seconds=3600)) < 30.0
    nxt = await d.next_observation("t2")
    assert not (getattr(nxt, "spectrum", None) and nxt.spectrum.get("leader") == "t1")
    assert "t2" not in d._members


async def test_dispatch_one_spectrum_at_a_time_and_busy_telescopes_are_not_fed():
    from .test_dispatch import make

    d = make(
        [_rv_group("rv1", priority=3.0), _rv_group("rv2", priority=2.0), _img_group()],
        limits=_limits(),
        instruments=KIWISPEC,
    )
    img = await d.next_observation("t2")  # t2 busy imaging (only t2 may)
    assert img.kind == "expose"
    lead = await d.next_observation("t1")
    assert lead.spectrum["feed"] == ["t1"]  # t2 is busy
    cands = {c.request.id: c for c in d.evaluate("t2")}
    assert "spectrograph in use by t1" in cands["rv2-r"].reasons


async def test_dispatch_feeds_a_spectrum_only_from_telescopes_whose_azimuth_window_allows():
    """A telescope with an azimuth window (``min_az``/``max_az``; the
    rehearsal's --az-window) does not feed a spectrum on a target outside it,
    nor lead one; a telescope without the window still takes it."""
    from .test_dispatch import make

    both = ["imager", "spectrograph"]
    limits = {
        "t1": tlimits(instruments=both),
        "t2": tlimits(instruments=both, min_az=180.0, max_az=300.0),  # west only
    }
    d = make([_rv_group("rv", ha=-1.0)], limits=limits, instruments=KIWISPEC)  # east
    assert any("azimuth" in r for r in {c.request.id: c for c in d.evaluate("t2")}["rv-r"].reasons)
    lead = await d.next_observation("t1")
    assert lead.spectrum["feed"] == ["t1"]


def _img_group():
    from .test_dispatch import group

    return group("img", -0.5, priority=5.0, telescopes=["t2"])


async def test_a_test_frame_spectrum_is_marked_in_its_sidecar(make_rig, tmp_path):
    """night1121 / A1: the spectrograph marked its frames as tests (``"test":
    true`` in each result) but the sequencer's science record dropped the
    mark (only calibrations kept it), so the sidecars and the spectra index
    looked like data."""
    plan = StaticPlan([spectrum_target(params={"iodine": "out"})], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan)
    rig.spec.test_frames = True
    await run_to_end(rig)
    [rec] = rig.sequencer.spectrum_records
    assert rec["kind"] == "science" and rec["test"] is True
    [side] = tmp_path.glob("minerva/kiwispec/n*/*.fits.json")
    assert json.loads(side.read_text())["test"] is True
    [index] = tmp_path.glob("minerva/kiwispec/n*/*.spectra.jsonl")
    assert json.loads(index.read_text().splitlines()[0])["test"] is True


async def test_an_ordinary_spectrum_has_no_test_mark(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target(params={"iodine": "out"})], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan)
    await run_to_end(rig)
    [rec] = rig.sequencer.spectrum_records
    assert "test" not in rec


# -- the fakes of the fault nights (tests/core/test_fault_nights.py) ------------------


async def test_an_outage_spectrograph_times_out_or_refuses_as_the_client_does():
    from robofast import Timeline

    spec = OutageSpectrograph(Timeline(), readout=0.0)
    job = await spec.expose(kind="science", exptime=5.0)
    spec.mode = "hang"
    t = time.monotonic()
    with pytest.raises(KiwiSpecError, match="ReadTimeout"):
        await spec.job(job["id"], wait=2.0)
    assert time.monotonic() - t == pytest.approx(12.0, abs=0.1)
    assert await spec.abort("cleanup") is False
    spec.mode = "down"
    with pytest.raises(KiwiSpecError, match="ConnectError"):
        await spec.expose(kind="science", exptime=1.0)
    assert spec.refused == 1
    spec.mode = None
    assert (await spec.job(job["id"]))["state"] == "done"  # the PC went on exposing
    second = await spec.expose(kind="science", exptime=5.0)
    with pytest.raises(KiwiSpecBusy):
        await spec.expose(kind="science", exptime=5.0)
    assert spec.running()["id"] == second["id"]


async def test_a_cloudy_guider_loses_its_star_then_fails_and_cannot_acquire():
    from robofast import Timeline

    g = CloudyGuider(Timeline(), "t1", fail_after=120.0, acquire_timeout=60.0)
    await g.start()
    g.set_clouds(True)
    await g.check()  # lost: the service re-acquires
    assert g.state() == "lost" and g.guiding
    g.set_clouds(False)
    assert g.state() == "guiding"
    g.set_clouds(True)
    await asyncio.sleep(120.0)
    with pytest.raises(GuiderError, match="failed"):
        await g.check()
    await g.stop()
    assert not g.guiding
    t = time.monotonic()
    with pytest.raises(GuiderError, match="not guiding after 60"):
        await g.start()
    assert time.monotonic() - t == pytest.approx(60.0, abs=0.1)
    g.set_clouds(False)
    await g.start()
    assert g.guiding and g.started_at is not None


# -- FAU autofocus before a spectrum (legacy acquireFocusGuide) ---------------------


class FocusingGuider(FakeGuider):
    def __init__(self, timeline, scope, *, result=None, error=None):
        super().__init__(timeline, scope)
        self.result = result or {"success": True, "method": "vcurve", "focus": 24400.0}
        self.error = error
        self.focus_calls = 0
        self.focus_kw = []
        self.focus_values = []

    async def autofocus(self, **kw):
        self.focus_calls += 1
        # The focus-model values the sequencer read (docs/autofocus.md).
        self.focus_values.append(kw.pop("values", None))
        self.focus_kw.append(kw)
        self._log("autofocus")
        if self.error:
            raise GuiderError(self.error)
        return self.result


def _focus_rig(make_rig, tmp_path, plan, **guider_kw):
    rig = rv_rig(make_rig, tmp_path, plan)
    rig.guiders = []
    for name in ("t1", "t2"):
        g = FocusingGuider(rig.timeline, name, **guider_kw)
        rig.sequencer.units[name].guider = g
        rig.guiders.append(g)
    return rig


async def test_regression_20261211_the_fau_is_focused_before_each_spectrum(make_rig, tmp_path):
    # onsky 2026-12-10/11: robofast never focused the FAU; T4 sat ~900
    # steps from its focus (legacy focused before every spectrum).
    plan = StaticPlan([spectrum_target("a"), spectrum_target("b")], ["t1", "t2"])
    rig = _focus_rig(make_rig, tmp_path, plan)
    await run_to_end(rig)
    for g in rig.guiders:
        assert g.focus_calls == 2
        calls = [c for c in g.calls if c in ("autofocus", "start")]
        assert calls == ["autofocus", "start", "autofocus", "start"]
    assert len(events(rig, "fau_autofocus")) == 4
    assert len(rig.spec.science()) == 2


async def test_regression_20261211_each_target_s_fau_exposure_is_used(make_rig, tmp_path):
    """onsky 2026-12-11: the target's acquisition exposure (legacy
    fauexptime) never reached the guider, and the FAU autofocus exposed 2 s
    for a V 10.8 star (0 stars at every point). The guider gets the
    target's exposure and the autofocus uses it. By default there is no cap
    (onsky 2026-12-12: the night's first target, at 15 s, went unfocused
    under the 12 s cap)."""
    plan = StaticPlan(
        [
            spectrum_target("bright", acquisition={"exposure": 0.2}),
            spectrum_target("faint", acquisition={"exposure": 15.0}),
            spectrum_target("plain"),
        ],
        ["t1", "t2"],
    )
    rig = _focus_rig(make_rig, tmp_path, plan)
    await run_to_end(rig)
    for g in rig.guiders:
        starts = rig.timeline.events("start", f"guider.{g.scope}")
        assert [e.detail.get("exposure") for e in starts] == [0.2, 15.0, None]
        assert g.focus_kw == [{"target_exptime": 0.2}, {"target_exptime": 15.0}, {}]
    assert events(rig, "fau_autofocus_skipped") == []
    assert len(rig.spec.science()) == 3


async def test_a_configured_fau_exposure_cap_skips_fainter_targets(make_rig, tmp_path):
    plan = StaticPlan(
        [
            spectrum_target("bright", acquisition={"exposure": 0.2}),
            spectrum_target("faint", acquisition={"exposure": 15.0}),
        ],
        ["t1", "t2"],
    )
    rig = _focus_rig(make_rig, tmp_path, plan)
    rig.sequencer.config.fau_autofocus_max_exptime = 12.0
    await run_to_end(rig)
    for g in rig.guiders:
        assert g.focus_kw == [{"target_exptime": 0.2}]
    skipped = events(rig, "fau_autofocus_skipped")
    assert len(skipped) == 2 and all("15 s > 12 s" in e.detail["why"] for e in skipped)
    assert len(rig.spec.science()) == 2


async def test_regression_20261213_a_target_too_faint_to_focus_on_is_not_focused(
    make_rig, tmp_path
):
    """n20261213: HIP103393 (V 11.9) failed the FAU sweep ("0 usable points
    of 9") on both telescopes, two nights running, ~450 s each: defocused,
    a star that faint is below detection in 15 s through the 2% pickoff.
    fau_autofocus_max_mag skips it (the focus is kept); a target with no
    magnitude is still focused."""
    plan = StaticPlan(
        [
            spectrum_target("bright", acquisition={"exposure": 15.0, "mag": 8.4}),
            spectrum_target("faint", acquisition={"exposure": 15.0, "mag": 11.9}),
            spectrum_target("unknown", acquisition={"exposure": 15.0}),
        ],
        ["t1", "t2"],
    )
    rig = _focus_rig(make_rig, tmp_path, plan)
    rig.sequencer.config.fau_autofocus_max_mag = 11.4
    await run_to_end(rig)
    for g in rig.guiders:
        assert g.focus_kw == [{"target_exptime": 15.0}, {"target_exptime": 15.0}]
    skipped = events(rig, "fau_autofocus_skipped")
    assert len(skipped) == 2 and all("mag 11.9 > 11.4" in e.detail["why"] for e in skipped)
    assert {e.detail["target"].split()[0] for e in skipped} == {"faint"}
    assert len(rig.spec.science()) == 3
    # The magnitude is not an acquisition setting for the guider.
    for g in rig.guiders:
        assert all("mag" not in e.detail for e in rig.timeline.events("start", f"guider.{g.scope}"))


async def test_dispatch_passes_the_target_magnitude_to_the_spectrum():
    from .test_dispatch import make

    g = _rv_group("rv")
    g["requests"][0]["configurations"][0]["guiding_config"] = {
        "mode": "ON",
        "extra_params": {"target_mag": 11.9},
    }
    d = make([g], limits=_limits(), instruments=KIWISPEC)
    lead = await d.next_observation("t1")
    assert lead.spectrum["acquisition"]["mag"] == 11.9


async def test_a_failed_fau_focus_does_not_stop_the_spectrum(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target()], ["t1", "t2"])
    rig = _focus_rig(make_rig, tmp_path, plan, error="guider t1 POST /autofocus: 503 no star")
    await run_to_end(rig)
    assert len(events(rig, "fau_autofocus_failed")) == 2
    assert len(rig.spec.science()) == 1


async def test_a_guider_without_autofocus_is_asked_once(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target("a"), spectrum_target("b")], ["t1", "t2"])
    rig = _focus_rig(
        make_rig, tmp_path, plan, error="guider POST /autofocus: 409 no autofocus config"
    )
    await run_to_end(rig)
    assert all(g.focus_calls == 1 for g in rig.guiders)
    assert len(rig.spec.science()) == 2


class OffsetGuider(FocusingGuider):
    """A guider with a fiber focus offset and a fiber offset (JDE 2026-12-11)."""

    def __init__(self, timeline, scope):
        super().__init__(
            timeline,
            scope,
            result={
                "success": True,
                "method": "vcurve",
                "focus": 24400.0,
                "fiber_focus_offset": 300.0,
                "fiber_focus_clamped": False,
                "focuser_position": 24700,
            },
        )

    async def status(self):
        st = await super().status()
        st["target"] = [950.0, 615.5]
        st["fiber_nominal"] = [949.0, 617.0]
        st["fiber_offset"] = [1.0, -1.5]
        st["fiber_focus"] = {
            "fiber_focus_best": 24400.0,
            "fiber_focus_offset": 300.0,
            "fiber_focus_offset_mm": 0.3,
            "fiber_focus_clamped": False,
            "focuser_position": 24700,
        }
        return st


async def test_the_fiber_offsets_reach_the_event_the_header_and_the_sidecar(make_rig, tmp_path):
    plan = StaticPlan([spectrum_target()], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan)
    for name in ("t1", "t2"):
        rig.sequencer.units[name].guider = OffsetGuider(rig.timeline, name)
    await run_to_end(rig)
    for e in events(rig, "fau_autofocus"):
        assert e.detail["focus"] == 24400.0 and e.detail["fiber_focus_offset"] == 300.0
        assert e.detail["focuser_position"] == 24700
    [frame] = rig.spec.science()
    for snap in frame["header"]["telescopes"].values():
        # XFIBER is the fiber pixel, not the setpoint; the offset beside it.
        assert (snap["fiber_x"], snap["fiber_y"]) == (949.0, 617.0)
        assert (snap["fiber_dx"], snap["fiber_dy"]) == (1.0, -1.5)
        assert snap["defocus_mm"] == 0.3 and snap["fiber_focus_offset"] == 300.0
    [rec] = rig.sequencer.spectrum_records
    g = rec["guide"]["t1"]
    assert g["fiber_offset"] == [1.0, -1.5] and g["fiber_nominal"] == [949.0, 617.0]
    assert g["fiber_focus"]["focuser_position"] == 24700
