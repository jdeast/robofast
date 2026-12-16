"""Fiber-focus and fiber-position sweeps on one telescope (JDE 2026-12-11).

For a telescope that an operator already holds in a manual session (the
console's **Manual control**: ``take``, ``slew`` to a bright star,
``guide_start``) and that is guiding: step the FAU focuser away from the
guider's best focus (``POST /focus_offset`` on the guider), or the guide
setpoint away from the fiber pixel (``POST /fiber_offset``), take one
KiwiSpec spectrum fed by that telescope alone at each point, and log every
point to a JSONL file. The spectra's flux against the offset says where
the fiber's focus and centre are, relative to the guide camera's; the
results go into the guider config's ``autofocus.fiber_focus_offset`` and
``guide.fiber_offset`` (docs/guider.md, "Fiber offsets").

Every sweep interleaves the zero point with the offsets (0, a, 0, b, 0,
...), so each offset point has a baseline on both sides and slow changes
of seeing, transparency and wind cancel. It ends at zero offset whatever
happens (an error, Ctrl-C).

A **wind gate**: the sweep does not start while the sustained wind is
over ``--max-wind`` (mph, default 20), and pauses before each point while
it is (for up to ``--wind-wait`` s, then it stops). The wind is read from
the weather server's ObservingConditions (``windspeed``, ``windgust``;
m/s) and logged with each point. An unreadable wind counts as too windy
unless ``--allow-unknown-wind``.

The sweep moves only what the guider and the spectrograph service own:
the FAU focuser (within its configured travel), the guide setpoint (at
most :data:`~robofast.guider.loop.MAX_FIBER_OFFSET` px), the guide loop
(restarted when guiding is lost, below), and spectra through the
KiwiSpec service's queue (it waits its turn behind any other client).
It never slews, and it does not take or release the manual session.

A **hunt** (``hunt``) looks for a fiber whose pixel is not known (T4,
2026-12-14: no light at the configured pixel): the guide setpoint visits a
grid of ``--step-px`` around the fiber pixel, out to ``--radius-px``,
nearest first (a spiral), one short spectrum each, with no zero points
between (the zero is the baseline: the first point). It stops at the
first point with light, logs ``found`` with the offset, and goes back to
zero; the offset goes into the guider config's ``guide.fiber_offset`` by
hand, after a refining ``xy`` sweep there.

The light is measured in the raw frame (MINERVA has no exposure meter):
``--frame-command`` is a shell command that writes the raw frame named
``{file}`` to stdout (where the frames are depends on the site). The frame
is median-binned 4x4 (cosmic rays drop out) and the light is the summed
excess (ADU) of the bins more than 3 sigma over the frame's median, as is
(``light``) and against the first point's frame (``light_diff``). A point
has light when ``light_diff`` exceeds ``--found-min`` and ``light``
exceeds ``--found-factor`` x the first point's. Any other telescope
feeding the spectrograph would look like light, unless ``--mask-frame``
names a bright frame of theirs: their traces, and bins under
``--light-adu``, are then not counted, so they may go on observing during
the hunt. Without ``--frame-command`` the exposure meter's counts are
used, where a spectrograph has one.

**Guiding lost** (2026-12-15: T4's guider failed on its fourth star loss
mid-hunt and the hunt stopped; JDE: "we shouldn't just give up, we should
restart the acquisition"). A guider that is not guiding before a point
(``failed``, ``stopped``, ``idle``, or still ``lost``/``acquiring`` after
``--guide-wait``) is started again on the same target (``guide_start``,
as the operator's; logged ``guide_restarted``), the point's offset put
back, and the point taken once it guides; a focus sweep restarts at zero
focus offset, where the star is sharp. A point whose spectrum saw the star
lost or reacquired is redone (``point_redo``; the frame is not counted).
Up to ``--guide-restarts`` (3) restarts and redos per point: restarts that
all fail stop the sweep (at zero), a point that keeps losing its star is
logged as it is. The partner (``--with-telescope``) is restarted in the
same way, up to ``--guide-restarts`` tries per point; one that does not
guide feeds that exposure unlogged and is tried again at the next point.

A **Moon-limb hunt** (``limb``, :mod:`robofast.sites.minerva.fiber_limb`)
finds a fiber anywhere in the FAU field in ~10-20 short spectra, with the
Moon's bright limb as a moving half-plane: each step slews (the
sequencer's manual ``slew``) so the limb crosses the field, takes a 1-3 s
spectrum and FAU frames (the guider's ``/snapshot``) at the same time; the
trace's light says whether the fiber was lit, dark or on the edge, the FAU
frame which pixels were lit, and the next limb halves the pixels still
possible. It needs the telescope in a manual session, not guiding, the
Moon over 20 deg; it moves nothing but the telescope, only by ``slew``.

Run it (docs/fiber_sweep.md)::

    python -m robofast.sites.minerva.fiber_sweep focus --telescope T1 \\
        --guider http://127.0.0.1:8141 --kiwispec http://127.0.0.1:8130 \\
        --weather 127.0.0.1:11111 --log fibfoc_t1.jsonl

    python -m robofast.sites.minerva.fiber_sweep limb --telescope T4 \\
        --control-dir <the enclosure's control dir> --guider http://127.0.0.1:8144 \\
        --kiwispec http://127.0.0.1:8130 --weather 127.0.0.1:11111 \\
        --frame-command '<command printing {file}>' --trace-frame <T4 daylight frame> \\
        --light-adu 5 --exptime 2 --max-steps 20 --log limb.jsonl

``--dry-run`` runs the same sweep against in-process fakes (no network,
seconds instead of exposures), for rehearsing the arguments and the log;
for ``limb`` it first prints the first placement for the real Moon (now,
or ``--at``).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

log = logging.getLogger("robofast.fiber_sweep")

#: The focus sweep (um at the focuser), interleaved with the zero point.
FOCUS_UM = (0, 600, 0, 900, 0, 300, 0, 1200, 0)
#: The xy sweep's amplitudes (arcsec); each makes 0, +x, 0, -x, 0, +y, 0, -y, 0.
XY_ARCSEC = (0.5, 1.0)
MPH = 0.44704  # m/s


def focus_points(offsets_um: list[float], um_per_step: float) -> list[dict[str, Any]]:
    """The focus sweep's points: offsets in um, as focuser steps."""
    if um_per_step <= 0:
        raise ValueError("um_per_step must be positive")
    return [
        {"sweep": "focus", "offset_um": float(u), "offset_steps": round(u / um_per_step)}
        for u in offsets_um
    ]


def xy_points(amplitudes: list[float], plate_scale: float) -> list[dict[str, Any]]:
    """The xy sweep's points (arcsec on the sky -> FAU px): for each
    amplitude a: 0, +x, 0, -x, 0, +y, 0, -y, 0 (no zero repeated between
    amplitudes)."""
    if plate_scale <= 0:
        raise ValueError("plate_scale must be positive")
    pts: list[tuple[float, float]] = [(0.0, 0.0)]
    for a in amplitudes:
        for d in ((a, 0.0), (-a, 0.0), (0.0, a), (0.0, -a)):
            pts += [d, (0.0, 0.0)]
    return [
        {
            "sweep": "xy",
            "dx_arcsec": dx,
            "dy_arcsec": dy,
            "dx_px": round(dx / plate_scale, 4),
            "dy_px": round(dy / plate_scale, 4),
        }
        for dx, dy in pts
    ]


def hunt_points(step_px: float, radius_px: float, plate_scale: float) -> list[dict[str, Any]]:
    """The hunt's grid (FAU px, multiples of ``step_px`` within
    ``radius_px`` and the guider's offset limit), nearest the fiber pixel
    first, then by angle: a spiral outward from (0, 0)."""
    from robofast.guider.loop import MAX_FIBER_OFFSET

    if step_px <= 0 or radius_px < 0 or plate_scale <= 0:
        raise ValueError("step_px and plate_scale must be positive, radius_px >= 0")
    n = int(radius_px // step_px)
    pts = []
    for i in range(-n, n + 1):
        for j in range(-n, n + 1):
            dx, dy = i * step_px, j * step_px
            if math.hypot(dx, dy) <= radius_px + 1e-9 and max(abs(dx), abs(dy)) <= MAX_FIBER_OFFSET:
                pts.append((dx, dy))
    pts.sort(key=lambda d: (round(math.hypot(*d), 6), math.atan2(d[1], d[0]) % (2 * math.pi)))
    return [
        {
            "sweep": "hunt",
            "dx_px": float(dx),
            "dy_px": float(dy),
            "dx_arcsec": round(dx * plate_scale, 3),
            "dy_arcsec": round(dy * plate_scale, 3),
        }
        for dx, dy in pts
    ]


def object_name(p: dict[str, Any]) -> str:
    """The spectrum's object name: ``fibfoc+0600`` (um), ``fibxy+050-000``
    (hundredths of an arcsec). Only ``[A-Za-z0-9_+-]``, so the raw file
    keeps it as it is."""
    if p["sweep"] == "focus":
        return f"fibfoc{round(p['offset_um']):+05d}"
    if p["sweep"] == "hunt":  # FAU px
        return f"fibhunt{round(p['dx_px']):+04d}{round(p['dy_px']):+04d}"
    return f"fibxy{round(p['dx_arcsec'] * 100):+04d}{round(p['dy_arcsec'] * 100):+04d}"


# -- the services ------------------------------------------------------------------------


class Weather:
    """The weather server's ObservingConditions wind (read only)."""

    def __init__(self, address: str, number: int = 0, timeout: float = 5.0) -> None:
        self.base = f"http://{address}/api/v1/observingconditions/{number}"
        self.timeout = timeout

    async def wind(self) -> dict[str, float | None]:
        import httpx

        out: dict[str, float | None] = {}
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as c:
            for member in ("windspeed", "windgust"):
                try:
                    r = await c.get(f"{self.base}/{member}", params={"ClientID": 1})
                    d = r.json()
                    ok = r.status_code == 200 and not d.get("ErrorNumber")
                    out[member] = float(d["Value"]) if ok else None
                except Exception as exc:
                    log.warning("weather %s: %r", member, exc)
                    out[member] = None
        return out


#: Guide-window margin (FAU px) round a hunt's farthest setpoint: the
#: guider recentres its window on a setpoint within 4 px of its edge, and
#: a star wandering 10 px (T4 in wind) must stay inside it.
ROI_MARGIN = 16.0


class Sweep:
    def __init__(self, args: argparse.Namespace, guider: Any, spec: Any, weather: Any) -> None:
        self.args, self.guider, self.spec, self.weather = args, guider, spec, weather
        self.log_path = Path(args.log)
        self.sleep = asyncio.sleep
        self.now = time.monotonic
        #: The hunt's frame fetcher (file name -> binned image); tests and
        #: the dry run set it, else ``--frame-command`` is used.
        self.fetch: Any = None
        #: ``--with-telescope``'s guider: a second telescope that runs a
        #: focus sweep in the same exposures (its own trace), in lockstep.
        self.partner: Any = None
        self.partner_points: list[dict[str, Any]] = []
        #: What a restart's ``guide_start`` passes (:func:`_start_params`),
        #: from each guider's status while it guided.
        self.guide_params: dict[str, Any] = {}
        self.partner_params: dict[str, Any] = {}

    def virtual_time(self) -> None:
        """The dry run's clock: every wait passes at once, and is counted."""
        t = [0.0]

        async def sleep(s: float) -> None:
            t[0] += max(float(s), 0.0)
            await asyncio.sleep(0)

        self.sleep, self.now = sleep, lambda: t[0]

    # -- logging --

    def write(self, row: dict[str, Any]) -> None:
        row = {"time": datetime.now(UTC).isoformat(timespec="milliseconds"), **row}
        with self.log_path.open("a") as f:
            f.write(json.dumps(row, default=str) + "\n")
        log.info("%s", json.dumps(row, default=str)[:400])

    # -- the gates --

    async def wind(self) -> tuple[bool, dict[str, Any]]:
        """(calm enough, the reading in mph)."""
        w = await self.weather.wind()
        speed, gust = w.get("windspeed"), w.get("windgust")
        rec = {
            "wind_mph": None if speed is None else round(speed / MPH, 1),
            "gust_mph": None if gust is None else round(gust / MPH, 1),
        }
        if speed is None:
            return bool(self.args.allow_unknown_wind), rec
        return speed / MPH <= self.args.max_wind, rec

    async def wait_for_calm(self) -> dict[str, Any]:
        t0 = self.now()
        while True:
            calm, rec = await self.wind()
            if calm:
                return rec
            waited = self.now() - t0
            if waited >= self.args.wind_wait:
                raise SweepStopped(
                    f"wind {rec['wind_mph']} mph over {self.args.max_wind} mph for {waited:.0f} s"
                )
            self.write({"event": "wind_pause", **rec, "max_wind_mph": self.args.max_wind})
            await self.sleep(self.args.wind_poll)

    async def guiding(self, p: dict[str, Any]) -> dict[str, Any]:
        """The guider's status once it is guiding at point ``p``: a guider
        that has given up (or is still not guiding after ``--guide-wait``)
        is started again on the same target, up to ``--guide-restarts``
        times (module doc, "Guiding lost"); then the sweep stops."""
        a = self.args
        restarts = 0
        t0 = self.now()
        while True:
            st = await self.guider.status()
            state = st.get("state")
            if state == "guiding":
                self.guide_params = _start_params(st, self.guide_params)
                return st
            gave_up = state in ("failed", "stopped", "idle")
            if gave_up or self.now() - t0 >= a.guide_wait:
                if restarts >= a.guide_restarts:
                    raise SweepStopped(
                        f"guider {state}: {st.get('reason')} ({restarts} restarts did not guide)"
                    )
                restarts += 1
                await self.restart(self.guider, self.guide_params, p, "guide", state, st)
                t0 = self.now()
                continue
            await self.sleep(1.0)

    async def restart(
        self,
        g: Any,
        params: dict[str, Any],
        p: dict[str, Any] | None,
        who: str,
        state: Any,
        st: dict[str, Any],
    ) -> bool:
        """Start guider ``g`` again on the same target (``params``), at
        zero focus offset for a focus point, then put point ``p``'s offset
        back. Logged; True if it guides."""
        a = self.args
        focus = who == "partner" or (p is not None and p["sweep"] == "focus")
        row = {"event": f"{who}_restart", "state": state, "reason": st.get("reason")}
        try:
            await g.stop("fiber sweep: restarting the acquisition")
            if focus:
                await g.focus_offset(0)
            await g.start(**params)
        except Exception as exc:
            self.write({**row, "event": f"{who}_restart_failed", "error": repr(exc)})
            return False
        self.write({**row, "event": f"{who}_restarted"})
        if p is not None and who == "guide":
            await self.move(p)
            await self.sleep(a.settle)
        return True

    # -- one point --

    async def frame_light(self, file: str) -> np.ndarray:
        """The raw frame, fetched by ``--frame-command`` and median-binned
        (:func:`binned`). The frame may land a little after its job ends."""
        import shlex

        from robofast.devices.kiwispec_fits import read_raw

        cmd = self.args.frame_command.format(file=shlex.quote(file))
        err = b""
        for attempt in range(self.args.frame_tries):
            if attempt:
                await self.sleep(self.args.frame_wait)
            proc = await asyncio.create_subprocess_shell(
                cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            raw, err = await proc.communicate()
            if proc.returncode == 0 and raw:
                return binned(read_raw(raw)[1])
        raise SweepStopped(f"frame {file} not fetched: {err.decode(errors='replace')[-200:]}")

    async def move(self, p: dict[str, Any]) -> dict[str, Any]:
        if p["sweep"] == "focus":
            return await self.guider.focus_offset(p["offset_steps"])
        return await self.guider.fiber_offset(p["dx_px"], p["dy_px"])

    async def partner_move(self, i: int) -> dict[str, Any] | None:
        """Step the partner to its focus point for exposure ``i`` (cycling
        through its sweep), restarting its guiding first if it is not
        guiding (module doc, "Guiding lost"). A partner failure is logged,
        never stops the sweep: the partner then just feeds at whatever
        focus it has."""
        if self.partner is None or not self.partner_points:
            return None
        pp = self.partner_points[i % len(self.partner_points)]
        try:
            st = await self.partner.status()
            tries = 0
            while st.get("state") != "guiding":
                # Its star is gone (lost at a far focus, or its guider gave
                # up): start it again on the same target, at zero focus
                # offset, up to --guide-restarts tries for this point; one
                # that does not guide feeds this exposure unlogged and is
                # tried again at the next (2026-12-15: T1 lost its star at
                # +900 um; JDE: restart the acquisition, don't give up).
                if tries >= self.args.guide_restarts:
                    self.write(
                        {
                            "event": "partner_not_guiding",
                            "index": i,
                            "state": st.get("state"),
                            "reason": st.get("reason"),
                            "tries": tries,
                        }
                    )
                    return None
                tries += 1
                await self.restart(
                    self.partner, self.partner_params, None, "partner", st.get("state"), st
                )
                st = await self.partner.status()
            self.partner_params = _start_params(st, self.partner_params)
            r = await self.partner.focus_offset(pp["offset_steps"])
        except Exception as exc:
            self.write({"event": "partner_error", "index": i, "error": repr(exc)})
            return None
        return {**pp, "focuser_position": r.get("focuser_position"), "state": st.get("state")}

    async def partner_light(
        self, i: int, pp: dict[str, Any], file: str | None, fetch: Any, pmask: Any, floor: float
    ) -> None:
        """Log the partner's point and its light on its own trace."""
        light = None
        if fetch is not None and pmask is not None and file:
            try:
                light = excess(await fetch(file), mask=pmask, floor=floor)
            except Exception as exc:
                self.write({"event": "partner_error", "index": i, "error": repr(exc)})
        self.write(
            {
                "event": "partner_point",
                "index": i,
                "telescope": self.args.with_telescope,
                **pp,
                "frame": file,
                "light": light,
            }
        )

    async def expose(self, p: dict[str, Any], st: dict[str, Any]) -> dict[str, Any]:
        """One spectrum fed by this telescope; the guider sampled while it
        exposes. Returns the job's result and the guide statistics."""
        a, tel = self.args, self.args.telescope
        ff = st.get("fiber_focus") or {}
        fib = st.get("fiber_nominal") or st.get("target") or [None, None]
        off = st.get("fiber_offset") or [None, None]
        snap = {
            "object": object_name(p),
            "guide_state": st.get("state"),
            "fiber_x": fib[0],
            "fiber_y": fib[1],
            "fiber_dx": off[0],
            "fiber_dy": off[1],
            "defocus_mm": ff.get("fiber_focus_offset_mm"),
            "fiber_focus_offset": ff.get("fiber_focus_offset"),
        }
        frame = {
            "kind": "science",
            "exptime": a.exptime,
            "object": object_name(p),
            "telescopes": [tel],
            "header": {"telescopes": {tel: {k: v for k, v in snap.items() if v is not None}}},
        }
        if self.partner is not None:
            # The partner feeds the same exposure (its own trace).
            frame["telescopes"].append(a.with_telescope)
        if a.iodine is not None:
            frame["iodine"] = a.iodine
        job = await self.spec.expose(**frame)
        samples: list[dict[str, Any]] = []
        t0 = self.now()
        try:
            while True:
                view = await self.spec.job(job["id"], wait=min(5.0, a.exptime))
                try:
                    gs = await self.guider.status()
                    samples.append({"state": gs.get("state"), **(gs.get("telemetry") or {})})
                except Exception as exc:
                    samples.append({"error": repr(exc)})
                if view.get("state") in ("done", "failed", "aborted"):
                    break
                await self.sleep(0.0)
                if self.now() - t0 > a.exptime + a.job_timeout:
                    await self.spec.abort(
                        f"fiber sweep: not finished in {a.exptime + a.job_timeout} s"
                    )
                    raise SweepStopped(f"spectrum job {job['id']} overran")
        except (asyncio.CancelledError, KeyboardInterrupt):
            # Ctrl-C or SIGTERM: free the spectrograph now (2026-12-16: a
            # job kept its lease 28 s after the sweep was interrupted).
            await asyncio.shield(self.spec.abort("fiber sweep interrupted"))
            raise
        if view.get("state") != "done":
            raise SweepStopped(f"spectrum job {job['id']} {view.get('state')}: {view.get('error')}")
        res = (view.get("results") or [{}])[-1]
        return {"job": job["id"], "result": res, "guide": _guide_stats(samples)}

    # -- the sweep --

    async def run(self, points: list[dict[str, Any]]) -> int:
        a = self.args
        calm, rec = await self.wind()
        self.write({"event": "start", "points": len(points), "args": _args(a), **rec})
        if not calm:
            self.write({"event": "refused", "why": "wind", **rec, "max_wind_mph": a.max_wind})
            return 3
        done = 0
        baseline: float | None = None
        ref: np.ndarray | None = None
        fetch = self.fetch or (self.frame_light if a.frame_command else None)
        mask: np.ndarray | None = None
        floor = 0.0
        if any(p["sweep"] == "hunt" for p in points) and a.mask_frame:
            if fetch is None:
                raise SystemExit("--mask-frame needs --frame-command")
            mask = trace_mask(await fetch(a.mask_frame))
            floor = a.light_adu
            self.write({"event": "mask", "frame": a.mask_frame, "masked": float(mask.mean())})
        if any(p["sweep"] == "hunt" for p in points) and getattr(a, "trace_frame", None):
            if fetch is None:
                raise SystemExit("--trace-frame needs --frame-command")
            # Count only the bins of the hunted fiber's trace: everything off
            # it (other telescopes observing, their focus sweeps) is masked.
            on = trace_mask(await fetch(a.trace_frame))
            mask = ~on if mask is None else (mask | ~on)
            floor = a.light_adu
            self.write(
                {"event": "mask", "trace_frame": a.trace_frame, "masked": float(mask.mean())}
            )
        pmask: np.ndarray | None = None
        if self.partner is not None and getattr(a, "with_trace_frame", None) and fetch is not None:
            pmask = ~trace_mask(await fetch(a.with_trace_frame))
        roi_restore = await self.widen_roi(points)
        try:
            for i, p in enumerate(points):
                redos = 0
                while True:
                    wind = await self.wait_for_calm()
                    moved = await self.move(p)
                    pp = await self.partner_move(i)
                    await self.sleep(a.settle)
                    st = await self.guiding(p)
                    out = await self.expose(p, st)
                    res = out["result"]
                    lost = out["guide"].get("lost_states")
                    if not lost or redos >= a.guide_restarts:
                        break
                    # The star was lost while it exposed: that frame's
                    # light is not the point's. Guide again, then redo it.
                    redos += 1
                    self.write(
                        {
                            "event": "point_redo",
                            "index": i,
                            **p,
                            "redo": redos,
                            "states": lost,
                            "frame": res.get("file"),
                            "job": out["job"],
                        }
                    )
                if pp is not None:
                    await self.partner_light(i, pp, res.get("file"), fetch, pmask, a.light_adu)
                self.write(
                    {
                        "event": "point",
                        "index": i,
                        **p,
                        "object": object_name(p),
                        "focuser_position": moved.get("focuser_position"),
                        "fiber_focus_clamped": moved.get("fiber_focus_clamped"),
                        "setpoint": moved.get("target"),
                        "fiber_nominal": moved.get("fiber_nominal", st.get("fiber_nominal")),
                        "plate_scale": st.get("plate_scale"),
                        **wind,
                        "guide": out["guide"],
                        "frame": res.get("file"),
                        "exptime": res.get("exptime"),
                        "fau_counts": res.get("fau_counts"),
                        "expmeter_counts": res.get("expmeter_counts"),
                        "test": res.get("test"),
                        "job": out["job"],
                    }
                )
                done += 1
                if p["sweep"] != "hunt":
                    continue
                if fetch is not None:
                    img = await fetch(res.get("file"))
                    if ref is None:
                        ref = img
                    light = excess(img, mask=mask, floor=floor)
                    diff = excess(img, ref, mask=mask, floor=floor)
                else:
                    counts = res.get("expmeter_counts")
                    if counts is None:
                        raise SweepStopped(
                            "no exposure-meter counts and no --frame-command: "
                            "the hunt cannot tell light"
                        )
                    light = float(counts)
                    diff = light - (baseline if baseline is not None else light)
                self.write({"event": "light", "index": i, "light": light, "light_diff": diff})
                if baseline is None:
                    baseline = light
                elif diff > a.found_min and light > a.found_factor * max(baseline, 1.0):
                    self.write(
                        {
                            "event": "found",
                            "index": i,
                            "dx_px": p["dx_px"],
                            "dy_px": p["dy_px"],
                            "light": light,
                            "light_diff": diff,
                            "baseline": baseline,
                            "frame": res.get("file"),
                        }
                    )
                    break
        except SweepStopped as exc:
            self.write({"event": "stopped", "why": str(exc), "done": done})
            return 2
        finally:
            await self.zero(points)
            if roi_restore is not None:
                try:
                    r = await asyncio.shield(self.guider.roi_size(roi_restore))
                    self.write({"event": "roi_restored", **_pick(r)})
                except BaseException as exc:
                    self.write({"event": "roi_restore_failed", "error": repr(exc)})
                    log.error("guide window not back at %d px: %r", roi_restore, exc)
            if self.partner is not None:
                try:
                    r = await asyncio.shield(self.partner.focus_offset(0))
                    self.write({"event": "partner_zeroed", **_pick(r)})
                except BaseException as exc:
                    self.write({"event": "partner_zero_failed", "error": repr(exc)})
                    log.error("partner focus not back at zero: %r: do it by hand", exc)
        self.write({"event": "end", "done": done})
        return 0

    async def widen_roi(self, points: list[dict[str, Any]]) -> int | None:
        """A hunt's guide window must hold every setpoint of the hunt: the
        guider recentres its window on a setpoint outside it, and the star
        (still at the last one) is then outside the window and lost
        (2026-12-15: T4 lost its star at every offset past ~28 px with a
        64 px window). The window (centred on the fiber pixel at offset 0)
        is widened to the hunt's radius plus ``ROI_MARGIN`` all round; the
        old size is returned, for the ``finally`` to put back (None: no
        change)."""
        hunt = [p for p in points if p["sweep"] == "hunt"]
        if not hunt:
            return None
        reach = max(max(abs(p["dx_px"]), abs(p["dy_px"])) for p in hunt)
        need = math.ceil(2 * (reach + ROI_MARGIN))
        st = await self.guider.status()
        size = st.get("roi_size")
        if size is None:
            self.write({"event": "roi_unknown", "need": need})
            log.warning(
                "guider reports no roi_size: a hunt past %.0f px may lose its star",
                need / 2 - ROI_MARGIN,
            )
            return None
        if int(size) >= need:
            return None
        await self.guider.fiber_offset(0.0, 0.0)  # the window centres on the fiber pixel
        r = await self.guider.roi_size(need)
        self.write({"event": "roi_widened", "from": int(size), "to": need, **_pick(r)})
        return int(size)

    async def zero(self, points: list[dict[str, Any]]) -> None:
        """Back to zero offset (shielded: also on Ctrl-C)."""
        sweep = points[0]["sweep"] if points else None
        try:
            if sweep == "focus":
                r = await asyncio.shield(self.guider.focus_offset(0))
            else:
                r = await asyncio.shield(self.guider.fiber_offset(0.0, 0.0))
            self.write({"event": "zeroed", "sweep": sweep, **_pick(r)})
        except BaseException as exc:
            self.write({"event": "zero_failed", "sweep": sweep, "error": repr(exc)})
            log.error("could not return to zero offset: %r: do it by hand", exc)


class SweepStopped(Exception):
    pass


BIN = 4


def binned(data: np.ndarray, block: int = BIN) -> np.ndarray:
    """The frame median-binned ``block`` x ``block`` (edges trimmed):
    cosmic rays and hot pixels drop out, the spectrum stays."""
    d = np.asarray(data, dtype=float)
    ny, nx = (d.shape[0] // block) * block, (d.shape[1] // block) * block
    d = d[:ny, :nx].reshape(ny // block, block, nx // block, block)
    return np.median(d, axis=(1, 3))


def excess(
    img: np.ndarray,
    ref: np.ndarray | None = None,
    block: int = BIN,
    k: float = 3.0,
    mask: np.ndarray | None = None,
    floor: float = 0.0,
) -> float:
    """Summed excess (ADU, unbinned) of the binned pixels more than ``k``
    sigma (robust, at least 0.5 ADU) and ``floor`` ADU above the median of
    ``img`` (minus ``ref``, if given), outside ``mask``: the light in a
    frame that is mostly dark. On KiwiSpec (2026-12-14, 4x4 bins) two
    darks differ by ~4e4, a 30 min spectrum of a V~10 star gives ~1.5e6."""
    d = img if ref is None else img - ref
    d = d - np.median(d)
    sigma = max(1.4826 * float(np.median(np.abs(d))), 0.5)
    hit = d > max(k * sigma, floor)
    if mask is not None:
        hit &= ~mask
    return float(d[hit].sum() * block * block)


def trace_mask(img: np.ndarray, frac: float = 0.05, grow: int = 1) -> np.ndarray:
    """The bins of a binned frame with the other telescopes' traces: over
    ``frac`` of its 99.9th percentile above the median, grown by ``grow``
    bins. On KiwiSpec (n20261213, V~3 T1+T2 frame) this masks ~38 % of the
    bins and leaves <2e5 ADU over 30 ADU/bin in any T1+T2 frame; the
    traces repeat every ~19 bins (T2, T1 +4), so the other fibers' fall
    between them."""
    d = img - np.median(img)
    m = d > frac * float(np.percentile(d, 99.9))
    if grow > 0:
        from numpy.lib.stride_tricks import sliding_window_view

        w = 2 * grow + 1
        m = sliding_window_view(np.pad(m, grow), (w, w)).any(axis=(2, 3))
    return m


def _pick(r: dict[str, Any]) -> dict[str, Any]:
    keys = ("focuser_position", "fiber_focus_offset", "fiber_offset", "target", "roi_size")
    return {k: r.get(k) for k in keys if k in r}


def _args(a: argparse.Namespace) -> dict[str, Any]:
    return {k: v for k, v in vars(a).items() if k not in ("func",)}


def _start_params(st: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
    """A restart's ``guide_start`` parameters, as the operator's: nothing
    but the last acquisition's sky position, if it had one (the service
    keeps the declination, and uses its default exposures, as for the
    console's ``guide_start``); ``old`` if the status has none."""
    radec = (st.get("acquisition_sample") or {}).get("target_radec")
    return {"target_radec": list(radec)} if radec is not None else old


def _guide_stats(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Means over the exposure of the guider's window statistics."""
    out: dict[str, Any] = {"samples": len(samples)}
    states = [s.get("state") for s in samples]
    out["all_guiding"] = bool(samples) and all(s == "guiding" for s in states)
    #: States that mean the star was not held (a status read that failed
    #: does not count): the point is redone (module doc, "Guiding lost").
    out["lost_states"] = sorted({s for s in states if s is not None and s != "guiding"})
    for k in ("residual_rms", "residual_rms_arcsec", "flux", "fwhm", "fwhm_arcsec"):
        v = [
            float(s[k])
            for s in samples
            if isinstance(s.get(k), int | float) and math.isfinite(float(s[k]))
        ]
        out[k] = round(sum(v) / len(v), 4) if v else None
    return out


# -- the dry run's fakes -----------------------------------------------------------------


class FakeGuider:
    """A guider guiding on a star; the focus offset and the setpoint move
    instantly, the flux falls with either (for a log that looks like one)."""

    def __init__(self, best: float = 24400.0, max_step: float = 60000.0) -> None:
        self.best, self.max_step = best, max_step
        self.position, self.offset = best, (0.0, 0.0)
        self.fiber = [949.3, 618.8]
        self.calls: list[tuple[str, Any]] = []
        self.roi = 64
        self.state = "guiding"

    async def status(self) -> dict[str, Any]:
        d = abs(self.position - self.best) / 1000.0 + math.hypot(*self.offset) / 4.0
        return {
            "state": self.state,
            "roi_size": self.roi,
            "fiber_nominal": self.fiber,
            "fiber_offset": list(self.offset),
            "target": [self.fiber[0] + self.offset[0], self.fiber[1] + self.offset[1]],
            "plate_scale": 0.265,
            "fiber_focus": {
                "fiber_focus_best": self.best,
                "fiber_focus_offset": self.position - self.best,
                "fiber_focus_offset_mm": (self.position - self.best) / 1000.0,
                "focuser_position": self.position,
            },
            "telemetry": {
                "residual_rms": 0.15,
                "residual_rms_arcsec": 0.04,
                "flux": 5.0e4 / (1.0 + d * d),
                "fwhm": 4.0 + 3.0 * d,
            },
        }

    async def focus_offset(self, offset: float) -> dict[str, Any]:
        self.calls.append(("focus_offset", offset))
        target = min(max(self.best + offset, 0.0), self.max_step)
        self.position = target
        return {
            "fiber_focus_best": self.best,
            "fiber_focus_offset": offset,
            "fiber_focus_offset_mm": offset / 1000.0,
            "fiber_focus_clamped": target != self.best + offset,
            "focuser_position": round(target),
            "base": "autofocus",
        }

    async def start(self, **params: Any) -> dict[str, Any]:
        self.calls.append(("start", params))
        self.state = "guiding"
        return await self.status()

    async def stop(self, reason: str = "requested") -> bool:
        self.calls.append(("stop", reason))
        self.state = "stopped"
        return True

    async def roi_size(self, size: int) -> dict[str, Any]:
        self.calls.append(("roi_size", size))
        self.roi = int(size)
        return {"roi_size": self.roi}

    async def fiber_offset(self, dx: float, dy: float) -> dict[str, Any]:
        self.calls.append(("fiber_offset", (dx, dy)))
        self.offset = (dx, dy)
        return {
            "fiber_nominal": self.fiber,
            "fiber_offset": [dx, dy],
            "target": [self.fiber[0] + dx, self.fiber[1] + dy],
        }


class FakeKiwiSpec:
    """A spectrograph that finishes each frame at once (a test frame). With
    ``guider`` and ``fiber`` (the true fiber offset from the configured
    pixel, FAU px), the exposure meter and the frame see light only near
    it. ``expmeter=False`` is MINERVA: no meter counts, only frames
    (:meth:`fake_frame`, the hunt's ``--frame-command`` in the dry run)."""

    def __init__(
        self,
        guider: FakeGuider | None = None,
        fiber: tuple[float, float] | None = None,
        expmeter: bool = True,
        others: bool = False,
    ) -> None:
        self.frames: list[dict[str, Any]] = []
        self.guider, self.fiber, self.expmeter = guider, fiber, expmeter
        self.others = others
        self.counts: list[float] = []
        self.fetched: list[str] = []

    async def expose(self, **frame: Any) -> dict[str, Any]:
        self.frames.append(frame)
        counts = 120.0
        if self.guider is not None and self.fiber is not None:
            d = math.hypot(
                self.guider.offset[0] - self.fiber[0], self.guider.offset[1] - self.fiber[1]
            )
            counts += 2.0e5 * math.exp(-0.5 * (d / 3.0) ** 2)
        self.counts.append(counts)
        return {"id": len(self.frames), "state": "queued"}

    async def job(self, job_id: int, wait: float = 0.0) -> dict[str, Any]:
        f = self.frames[job_id - 1]
        name = f"n20261211.{f['object']}.test.{job_id:04d}.fits"
        res = {
            "file": name,
            "exptime": f["exptime"],
            "test": True,
            "fau_counts": None,
            "expmeter_counts": self.counts[job_id - 1] if self.expmeter else None,
        }
        return {"id": job_id, "state": "done", "results": [res]}

    async def abort(self, reason: str) -> dict[str, Any]:
        return {"ended": True}

    async def fake_frame(self, file: str) -> np.ndarray:
        """The binned frame ``file``: bias with noise, a cosmic ray, this
        telescope's traces as bright as the frame's meter counts say, and
        with ``others`` the other telescopes' traces (their brightness
        varies; ``mask`` names a frame of theirs alone, ``trace`` one of this
        telescope's alone)."""
        self.fetched.append(file)
        job = 0 if file in ("mask", "trace") else int(file.rsplit(".", 2)[-2])
        rng = np.random.default_rng(job)
        img = 512.0 + rng.normal(0.0, 1.0, (128, 128))
        img[rng.integers(128), rng.integers(128)] += 3000.0
        if job:
            img[10:118:12, 8:120] += self.counts[job - 1] / 1.0e3
        if file == "trace":  # lit through this fiber alone (daylight)
            img[10:118:12, 8:120] += 2000.0
            return img
        if self.others:
            img[4:118:12, 8:120] += 2000.0 * (1.0 + 0.5 * math.sin(job))
            img[3:118:12, 8:120] += 40.0  # their wings
            img[5:118:12, 8:120] += 40.0
        return img


class FakeWeather:
    def __init__(self, mph: list[float | None] | float | None = 8.0) -> None:
        self.mph = mph if isinstance(mph, list) else [mph]
        self.reads = 0

    async def wind(self) -> dict[str, float | None]:
        v = self.mph[min(self.reads, len(self.mph) - 1)]
        self.reads += 1
        if v is None:
            return {"windspeed": None, "windgust": None}
        return {"windspeed": v * MPH, "windgust": 1.5 * v * MPH}


# -- the command line --------------------------------------------------------------------


def _floats(s: str) -> list[float]:
    return [float(v) for v in s.split(",") if v.strip()]


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m robofast.sites.minerva.fiber_sweep",
        description="Fiber-focus or fiber-position sweep on one guiding telescope.",
    )
    p.add_argument("sweep", choices=("focus", "xy", "hunt", "limb"))
    p.add_argument("--telescope", required=True, help="as the KiwiSpec service names it (T1)")
    p.add_argument("--guider", help="the telescope's guider service URL")
    p.add_argument("--kiwispec", help="the KiwiSpec service URL")
    p.add_argument("--weather", help="the weather server (host:port, Alpaca)")
    p.add_argument("--log", required=True, help="JSONL log (appended)")
    p.add_argument("--exptime", type=float, help="s per spectrum (60; limb 2)")
    p.add_argument(
        "--iodine",
        default="none",
        help="in, out or none (default: the service's; MINERVA's stage is fixed 'in')",
    )
    p.add_argument(
        "--offsets-um",
        type=_floats,
        default=list(FOCUS_UM),
        help="focus offsets in um (default 0,600,0,900,0,300,0,1200,0)",
    )
    p.add_argument(
        "--um-per-step", type=float, default=1.0, help="focuser um per step (MINERVA 1.0)"
    )
    p.add_argument(
        "--xy-arcsec",
        type=_floats,
        default=list(XY_ARCSEC),
        help="xy amplitudes in arcsec (default 0.5,1.0)",
    )
    p.add_argument("--plate-scale", type=float, help="FAU arcsec/px (default: the guider's)")
    p.add_argument("--step-px", type=float, default=8.0, help="hunt grid step, FAU px (8)")
    p.add_argument("--radius-px", type=float, default=50.0, help="hunt radius, FAU px (50)")
    p.add_argument(
        "--found-factor", type=float, default=3.0, help="hunt: light over the first's x this (3)"
    )
    p.add_argument(
        "--found-min",
        type=float,
        default=5.0e5,
        help="hunt: and light over the first frame's above this (5e5 ADU)",
    )
    p.add_argument(
        "--frame-command",
        help="hunt: shell command writing the raw frame {file} to stdout",
    )
    p.add_argument(
        "--mask-frame",
        help="hunt: a bright frame of the other telescopes; their traces are not counted, "
        "so they may observe during the hunt",
    )
    p.add_argument(
        "--trace-frame",
        help="hunt: a frame lit through the hunted fiber (e.g. by daylight); only the bins of "
        "its traces are counted, so every other telescope may observe during the hunt",
    )
    p.add_argument(
        "--with-telescope",
        help="a second guiding telescope feeding the same exposures (its own trace), "
        "stepping through a focus sweep in lockstep (e.g. T1 during T4's hunt)",
    )
    p.add_argument("--with-guider", help="the second telescope's guider service URL")
    p.add_argument(
        "--with-offsets-um",
        type=_floats,
        default=list(FOCUS_UM),
        help="its focus offsets in um, cycled (default as --offsets-um)",
    )
    p.add_argument(
        "--with-trace-frame",
        help="a frame lit through its fiber: its light is counted on those traces only",
    )
    p.add_argument(
        "--light-adu", type=float, default=30.0, help="hunt with a mask: ADU per bin to count (30)"
    )
    p.add_argument("--frame-tries", type=int, default=6, help="hunt: fetch attempts (6)")
    p.add_argument("--frame-wait", type=float, default=10.0, help="hunt: s between attempts")
    p.add_argument("--settle", type=float, default=10.0, help="s after each move (10)")
    p.add_argument(
        "--skip", type=int, default=0, help="hunt: resume after this many grid points (0)"
    )
    p.add_argument("--max-wind", type=float, default=20.0, help="sustained wind limit, mph (20)")
    p.add_argument("--wind-wait", type=float, default=900.0, help="s to wait for calm (900)")
    p.add_argument("--wind-poll", type=float, default=30.0, help="s between wind reads (30)")
    p.add_argument("--allow-unknown-wind", action="store_true")
    p.add_argument("--guide-wait", type=float, default=120.0, help="s to wait for guiding")
    p.add_argument(
        "--guide-restarts",
        type=int,
        default=3,
        help="guiding restarts (and redos) per point before giving up on it (3)",
    )
    p.add_argument("--job-timeout", type=float, default=300.0, help="s past exptime per frame")
    p.add_argument("--queue-wait", type=float, default=900.0, help="s in the KiwiSpec queue")
    p.add_argument(
        "--dry-run", action="store_true", help="against in-process fakes; nothing is contacted"
    )
    p.add_argument("--dry-wind", type=float, default=8.0, help="the dry run's wind, mph")
    from robofast.sites.minerva import fiber_limb

    fiber_limb.add_arguments(p)
    return p


async def amain(
    argv: list[str] | None = None,
    fakes: tuple[Any, Any, Any] | None = None,
    partner: Any = None,
    limb: tuple[Any, ...] | None = None,
) -> int:
    a = parser().parse_args(argv)
    if a.iodine == "none":
        a.iodine = None
    if a.sweep == "limb":
        from robofast.sites.minerva import fiber_limb

        return await fiber_limb.amain(a, fakes=limb)
    if a.exptime is None:
        a.exptime = 60.0
    if a.dry_run or fakes is not None:
        guider, spec, weather = fakes or (FakeGuider(), FakeKiwiSpec(), FakeWeather(a.dry_wind))
    else:
        if not (a.guider and a.kiwispec and a.weather):
            raise SystemExit("--guider, --kiwispec and --weather are required (or --dry-run)")
        from robofast.devices.kiwispec_service import KiwiSpecRemote
        from robofast.guider.service import GuiderRemote

        guider = GuiderRemote(a.guider, scope=a.telescope, timeout=10.0)
        spec = KiwiSpecRemote(
            a.kiwispec, client=f"fiber_sweep/{a.telescope}", queue_wait=a.queue_wait
        )
        weather = Weather(a.weather)
    if a.sweep == "focus":
        points = focus_points(a.offsets_um, a.um_per_step)
    else:
        scale = a.plate_scale or (await guider.status()).get("plate_scale")
        if not scale:
            raise SystemExit("no plate scale: give --plate-scale (MINERVA FAU 0.265)")
        if a.sweep == "hunt":
            points = hunt_points(a.step_px, a.radius_px, float(scale))
            if a.skip:
                # Resume a hunt: the first point visited is the new baseline.
                points = points[a.skip :]
        else:
            points = xy_points(a.xy_arcsec, float(scale))
    sweep = Sweep(a, guider, spec, weather)
    if a.with_telescope:
        if a.dry_run or fakes is not None:
            sweep.partner = partner or FakeGuider()
        elif not a.with_guider:
            raise SystemExit("--with-telescope needs --with-guider")
        else:
            from robofast.guider.service import GuiderRemote

            sweep.partner = GuiderRemote(a.with_guider, scope=a.with_telescope, timeout=10.0)
        sweep.partner_points = focus_points(a.with_offsets_um, a.um_per_step)
    if a.dry_run or fakes is not None:
        sweep.virtual_time()
        if a.frame_command and hasattr(spec, "fake_frame"):
            sweep.fetch = spec.fake_frame
    return await sweep.run(points)


async def _main(argv: list[str] | None) -> int:
    """:func:`amain`, cancelled (so it aborts its spectrum and ends at zero)
    on SIGTERM as on Ctrl-C."""
    import signal

    task = asyncio.ensure_future(amain(argv))
    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
    except (NotImplementedError, RuntimeError):  # not the main thread
        pass
    try:
        return await task
    except asyncio.CancelledError:
        return 130


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        return asyncio.run(_main(argv))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
