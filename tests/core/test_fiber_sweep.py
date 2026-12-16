"""The fiber sweeps' tool (robofast.sites.minerva.fiber_sweep) against its fakes:
the interleaved points, the JSONL log, the wind gate, and the return to
zero offset whatever happens."""

from __future__ import annotations

import json

import numpy as np
import pytest

from robofast.guider.base import GuiderError
from robofast.sites.minerva import fiber_sweep as fs


def rows(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_points_interleave_the_zero_and_name_the_frames():
    pts = fs.focus_points(list(fs.FOCUS_UM), 1.0)
    assert [p["offset_steps"] for p in pts] == [0, 600, 0, 900, 0, 300, 0, 1200, 0]
    assert [p["offset_steps"] for p in fs.focus_points([0, 600], 2.0)] == [0, 300]
    xy = fs.xy_points([0.5], 0.25)
    assert [(p["dx_px"], p["dy_px"]) for p in xy] == [
        (0, 0), (2, 0), (0, 0), (-2, 0), (0, 0), (0, 2), (0, 0), (0, -2), (0, 0),
    ]  # fmt: skip
    assert len(fs.xy_points([0.5, 1.0], 0.265)) == 17
    assert fs.object_name(pts[1]) == "fibfoc+0600" and fs.object_name(pts[0]) == "fibfoc+0000"
    assert fs.object_name(xy[3]) == "fibxy-050+000"
    for p in pts + xy:
        assert all(c.isalnum() or c in "_+-" for c in fs.object_name(p))
    with pytest.raises(ValueError):
        fs.focus_points([0], 0.0)


async def test_dry_run_focus_sweep_logs_every_point_and_ends_at_zero(tmp_path):
    g, k, w = fs.FakeGuider(), fs.FakeKiwiSpec(), fs.FakeWeather(8.0)
    log = tmp_path / "f.jsonl"
    code = await fs.amain(["focus", "--telescope", "T1", "--log", str(log)], fakes=(g, k, w))
    assert code == 0
    r = rows(log)
    points = [x for x in r if x.get("event") == "point"]
    assert [p["offset_um"] for p in points] == [0, 600, 0, 900, 0, 300, 0, 1200, 0]
    assert [p["focuser_position"] for p in points][:2] == [24400, 25000]
    p = points[1]
    assert p["object"] == "fibfoc+0600" and p["frame"].startswith("n20261211.fibfoc+0600.test")
    assert p["wind_mph"] == 8.0 and p["gust_mph"] == 12.0
    assert p["guide"]["all_guiding"] and p["guide"]["flux"] < points[0]["guide"]["flux"]
    assert p["guide"]["residual_rms"] == 0.15 and p["guide"]["fwhm"] > 4.0
    # One spectrum per point, this telescope alone, 60 s, with its snapshot.
    assert len(k.frames) == 9 and all(f["telescopes"] == ["T1"] for f in k.frames)
    assert k.frames[1]["exptime"] == 60.0 and k.frames[1]["kind"] == "science"
    snap = k.frames[1]["header"]["telescopes"]["T1"]
    assert snap["defocus_mm"] == 0.6 and snap["fiber_x"] == 949.3
    assert g.calls[-1] == ("focus_offset", 0) and g.position == g.best
    assert r[-2]["event"] == "zeroed" and r[-1] == {**r[-1], "event": "end", "done": 9}


async def test_dry_run_xy_sweep_uses_the_guider_plate_scale(tmp_path):
    g, k, w = fs.FakeGuider(), fs.FakeKiwiSpec(), fs.FakeWeather(5.0)
    log = tmp_path / "xy.jsonl"
    args = ["xy", "--telescope", "T1", "--log", str(log), "--xy-arcsec", "0.53"]
    assert await fs.amain(args, fakes=(g, k, w)) == 0
    points = [x for x in rows(log) if x.get("event") == "point"]
    assert len(points) == 9 and points[1]["dx_px"] == 2.0 and points[1]["setpoint"][0] == 951.3
    assert g.calls[-1] == ("fiber_offset", (0.0, 0.0)) and g.offset == (0.0, 0.0)


async def test_the_wind_gate_refuses_to_start(tmp_path):
    g, k, w = fs.FakeGuider(), fs.FakeKiwiSpec(), fs.FakeWeather(25.0)
    log = tmp_path / "w.jsonl"
    code = await fs.amain(["focus", "--telescope", "T1", "--log", str(log)], fakes=(g, k, w))
    assert code == 3 and not k.frames
    assert [x["event"] for x in rows(log)][:2] == ["start", "refused"]
    # Unknown wind is too windy unless allowed.
    w = fs.FakeWeather(None)
    code = await fs.amain(["focus", "--telescope", "T1", "--log", str(log)], fakes=(g, k, w))
    assert code == 3
    w = fs.FakeWeather(None)
    args = ["focus", "--telescope", "T1", "--log", str(log), "--allow-unknown-wind"]
    assert await fs.amain(args, fakes=(g, k, w)) == 0


async def test_the_wind_gate_pauses_then_goes_on_or_stops_at_zero(tmp_path):
    # Calm at the start and the first point, a gust over the limit, calm again.
    g, k, w = fs.FakeGuider(), fs.FakeKiwiSpec(), fs.FakeWeather([8, 8, 8, 30, 30, 8])
    log = tmp_path / "p.jsonl"
    args = ["focus", "--telescope", "T1", "--log", str(log), "--max-wind", "20"]
    assert await fs.amain(args, fakes=(g, k, w)) == 0
    ev = [x["event"] for x in rows(log)]
    assert ev.count("wind_pause") == 2 and ev.count("point") == 9
    # Windy for longer than --wind-wait: stop, back to zero, no more frames.
    g, k, w = fs.FakeGuider(), fs.FakeKiwiSpec(), fs.FakeWeather([8, 8, 8, 30])
    log = tmp_path / "s.jsonl"
    code = await fs.amain([*args, "--log", str(log), "--wind-wait", "60"], fakes=(g, k, w))
    r = rows(log)
    assert code == 2 and len(k.frames) == 2
    stop = next(x for x in r if x["event"] == "stopped")
    assert "wind 30.0 mph" in stop["why"] and stop["done"] == 2
    assert r[-1]["event"] == "zeroed" and g.position == g.best


async def test_an_error_still_returns_to_zero(tmp_path):
    class Lost(fs.FakeGuider):
        async def status(self):
            st = await super().status()
            if self.position != self.best:
                st["state"] = "lost"
            return st

    g, k, w = Lost(), fs.FakeKiwiSpec(), fs.FakeWeather(8.0)
    log = tmp_path / "e.jsonl"
    args = ["focus", "--telescope", "T1", "--log", str(log), "--guide-wait", "5"]
    assert await fs.amain(args, fakes=(g, k, w)) == 2
    r = rows(log)
    assert any(x["event"] == "stopped" and "lost" in x["why"] for x in r)
    assert r[-1]["event"] == "zeroed" and g.position == g.best


def test_the_command_line_dry_run(tmp_path, capsys):
    log = tmp_path / "cli.jsonl"
    assert fs.main(["focus", "--telescope", "T1", "--log", str(log), "--dry-run"]) == 0
    assert sum(1 for x in rows(log) if x.get("event") == "point") == 9
    with pytest.raises(SystemExit):
        fs.main(["focus", "--telescope", "T1", "--log", str(log)])  # no URLs


# -- the hunt (T4, 2026-12-14: no light at the configured fiber pixel) -------------------


def test_hunt_points_spiral_out_within_the_offset_limit():
    pts = fs.hunt_points(8.0, 50.0, 0.265)
    d = [(p["dx_px"] ** 2 + p["dy_px"] ** 2) ** 0.5 for p in pts]
    assert (pts[0]["dx_px"], pts[0]["dy_px"]) == (0.0, 0.0)
    assert d == sorted(d) and max(d) <= 50.0
    assert len({(p["dx_px"], p["dy_px"]) for p in pts}) == len(pts)
    assert all(max(abs(p["dx_px"]), abs(p["dy_px"])) <= 50 for p in pts)
    assert fs.object_name(pts[1]) == "fibhunt+008+000"
    # A radius past the guider's limit is clipped to it (MAX_FIBER_OFFSET).
    assert all(max(abs(p["dx_px"]), abs(p["dy_px"])) <= 50 for p in fs.hunt_points(10, 80, 0.3))


async def test_the_hunt_stops_where_the_light_is_and_ends_at_zero(tmp_path):
    g = fs.FakeGuider()
    k = fs.FakeKiwiSpec(guider=g, fiber=(16.0, -8.0))
    w = fs.FakeWeather()
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--exptime", "10"]
    args += ["--found-min", "1000", "--found-factor", "5"]
    assert await fs.amain(args, fakes=(g, k, w)) == 0
    r = rows(log)
    [found] = [x for x in r if x["event"] == "found"]
    # The first point with light (partial overlap) stops it: within a step.
    assert abs(found["dx_px"] - 16.0) <= 8 and abs(found["dy_px"] + 8.0) <= 8
    assert found["light"] > 5 * found["baseline"]
    points = [x for x in r if x["event"] == "point"]
    assert points[0]["object"] == "fibhunt+000+000"
    assert len(points) == found["index"] + 1 < len(fs.hunt_points(8.0, 50.0, 0.265))
    assert g.offset == (0.0, 0.0) and r[-1]["event"] == "end"


async def test_a_hunt_that_finds_nothing_covers_the_grid(tmp_path):
    g = fs.FakeGuider()
    k = fs.FakeKiwiSpec(guider=g, fiber=None)
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--radius-px", "16"]
    assert await fs.amain(args, fakes=(g, k, fs.FakeWeather())) == 0
    r = rows(log)
    assert not [x for x in r if x["event"] == "found"]
    assert len([x for x in r if x["event"] == "point"]) == len(fs.hunt_points(8, 16, 0.265))
    assert g.offset == (0.0, 0.0)


async def test_regression_20261214_the_hunt_reads_the_light_from_the_frame(tmp_path):
    """MINERVA has no exposure meter (every sidecar: expmeter_counts None):
    the hunt measures the light in the raw frame (--frame-command)."""
    g = fs.FakeGuider()
    k = fs.FakeKiwiSpec(guider=g, fiber=(-8.0, 16.0), expmeter=False)
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--frame-command", "cat {file}"]
    assert await fs.amain(args, fakes=(g, k, fs.FakeWeather())) == 0
    r = rows(log)
    [found] = [x for x in r if x["event"] == "found"]
    assert abs(found["dx_px"] + 8.0) <= 8 and abs(found["dy_px"] - 16.0) <= 8
    assert found["light_diff"] > 5.0e5
    assert len(k.fetched) == found["index"] + 1
    lights = [x for x in r if x["event"] == "light"]
    assert lights[0]["light_diff"] == 0.0
    assert g.offset == (0.0, 0.0)


async def test_a_hunt_with_no_light_measure_stops(tmp_path):
    g = fs.FakeGuider()
    k = fs.FakeKiwiSpec(guider=g, fiber=(8.0, 0.0), expmeter=False)
    log = tmp_path / "hunt.jsonl"
    assert (
        await fs.amain(
            ["hunt", "--telescope", "T4", "--log", str(log)], fakes=(g, k, fs.FakeWeather())
        )
        == 2
    )
    r = rows(log)
    assert "cannot tell light" in next(x for x in r if x["event"] == "stopped")["why"]
    assert g.offset == (0.0, 0.0)


def test_the_light_ignores_cosmic_rays_and_sees_a_trace():
    rng = np.random.default_rng(1)
    raw = 512.0 + rng.normal(0.0, 4.0, (256, 256))
    dark = fs.binned(raw)
    hit = raw.copy()
    hit[100, 100] += 20000.0  # a cosmic ray: one pixel
    assert fs.excess(fs.binned(hit), dark) < 1.0e4
    lit = raw.copy()
    lit[60:63, 10:250] += 50.0  # a trace three pixels wide
    assert fs.excess(fs.binned(lit), dark) > 0.5 * 50.0 * 3 * 240


async def test_the_frame_command_fetches_the_named_frame(tmp_path):
    from astropy.io import fits

    data = np.full((64, 64), 500, dtype=np.uint16)
    data[20:24, :] = 900
    path = tmp_path / "n20261214.fibhunt+000+000.test.0001.fits"
    fits.PrimaryHDU(data).writeto(path)
    a = fs.parser().parse_args(
        [
            "hunt",
            "--telescope",
            "T4",
            "--log",
            str(tmp_path / "l"),
            "--frame-command",
            f"cat {tmp_path}/{{file}}",
        ]
    )
    sw = fs.Sweep(a, None, None, None)
    img = await sw.frame_light(path.name)
    assert img.shape == (16, 16) and fs.excess(img) == 400.0 * 16 * 16
    assert fs.excess(img, img) == 0.0


@pytest.mark.parametrize("masked", [True, False])
async def test_the_hunt_can_run_while_the_other_telescopes_observe(tmp_path, masked):
    """T1/T2 feed KiwiSpec during T4's hunt: with --mask-frame their
    traces are not counted and the hunt still finds T4's fiber; without
    it, their light swamps T4's and the fiber is missed (why the mask)."""
    g = fs.FakeGuider()
    k = fs.FakeKiwiSpec(guider=g, fiber=(16.0, 16.0), expmeter=False, others=True)
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--frame-command", "cat {file}"]
    if masked:
        args += ["--mask-frame", "mask"]
    assert await fs.amain(args, fakes=(g, k, fs.FakeWeather())) == 0
    r = rows(log)
    found = [x for x in r if x["event"] == "found"]
    if masked:
        assert next(x for x in r if x["event"] == "mask")["masked"] > 0.1
        assert abs(found[0]["dx_px"] - 16.0) <= 8 and abs(found[0]["dy_px"] - 16.0) <= 8
        assert k.fetched[0] == "mask"
    else:
        assert not found


async def test_a_partner_runs_its_focus_sweep_in_the_same_exposures(tmp_path):
    """JDE 2026-12-14: T1's fiber-focus sweep rides along with T4's hunt, in
    the same exposures (its own trace): every job names both telescopes, the
    partner cycles through its focus points, and ends back at zero."""
    g = fs.FakeGuider()
    k = fs.FakeKiwiSpec(guider=g, fiber=(400.0, 400.0))  # never found: full grid
    w = fs.FakeWeather()
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--exptime", "10"]
    args += ["--with-telescope", "T1", "--with-offsets-um", "0,600,0"]
    assert await fs.amain(args, fakes=(g, k, w)) == 0
    r = rows(log)
    assert all(f["telescopes"] == ["T4", "T1"] for f in k.frames) and k.frames
    pp = [x for x in r if x["event"] == "partner_point"]
    assert len(pp) == len([x for x in r if x["event"] == "point"])
    assert [x["offset_um"] for x in pp[:6]] == [0.0, 600.0, 0.0, 0.0, 600.0, 0.0]
    assert all(x["telescope"] == "T1" for x in pp)
    [z] = [x for x in r if x["event"] == "partner_zeroed"]
    assert z["fiber_focus_offset"] == 0 and r[-1]["event"] == "end"


async def test_regression_20261214_a_trace_frame_counts_only_the_hunted_fiber(tmp_path):
    """--trace-frame (T4's daylight frame, n20261214.daysky_T4_test2): only
    the bins of T4's traces count, so T1/T2 may observe (and sweep focus)
    during the hunt and the fiber is still found."""
    g = fs.FakeGuider()
    k = fs.FakeKiwiSpec(guider=g, fiber=(16.0, 16.0), expmeter=False, others=True)
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--frame-command", "cat {file}"]
    args += ["--trace-frame", "trace"]
    assert await fs.amain(args, fakes=(g, k, fs.FakeWeather())) == 0
    r = rows(log)
    m = next(x for x in r if x["event"] == "mask")
    assert m["trace_frame"] == "trace" and 0.5 < m["masked"] < 1.0
    [found] = [x for x in r if x["event"] == "found"]
    assert abs(found["dx_px"] - 16.0) <= 8 and abs(found["dy_px"] - 16.0) <= 8


async def test_a_hunt_resumes_after_skip_points(tmp_path):
    """--skip N resumes a stopped hunt at grid point N (2026-12-15: restarted
    after 44 dark points without redoing them)."""
    g = fs.FakeGuider()
    k = fs.FakeKiwiSpec(guider=g, fiber=(400.0, 400.0))
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--skip", "44"]
    assert await fs.amain(args, fakes=(g, k, fs.FakeWeather())) == 0
    pts = [x for x in rows(log) if x["event"] == "point"]
    grid = fs.hunt_points(8.0, 50.0, 0.265)
    assert len(pts) == len(grid) - 44
    assert (pts[0]["dx_px"], pts[0]["dy_px"]) == (grid[44]["dx_px"], grid[44]["dy_px"])


async def test_regression_20261215_a_hunt_widens_the_guide_window_to_its_radius(tmp_path):
    """2026-12-15: T4 lost its star at every hunt offset past ~28 px: the
    guider recentres its 64 px window on a setpoint outside it, away from
    the star. The hunt widens the window to its radius (plus margin) round
    the fiber pixel first, and puts the old size back at the end."""
    g = fs.FakeGuider()
    k = fs.FakeKiwiSpec(guider=g, fiber=(400.0, 400.0))  # never found: full grid
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--radius-px", "48"]
    assert await fs.amain(args, fakes=(g, k, fs.FakeWeather())) == 0
    r = rows(log)
    [w] = [x for x in r if x["event"] == "roi_widened"]
    assert w["from"] == 64 and w["to"] >= 2 * 48 + 2 * 4
    rois = [c for c in g.calls if c[0] == "roi_size"]
    assert rois == [("roi_size", w["to"]), ("roi_size", 64)] and g.roi == 64
    # Widened at offset zero (centred on the fiber pixel), before any hunt point.
    i = g.calls.index(("roi_size", w["to"]))
    assert g.calls[i - 1] == ("fiber_offset", (0.0, 0.0))
    assert not [c for c in g.calls[:i] if c[0] == "fiber_offset" and c[1] != (0.0, 0.0)]
    assert [x for x in r if x["event"] == "roi_restored"]


async def test_a_hunt_inside_the_guide_window_leaves_it_alone(tmp_path):
    g = fs.FakeGuider()
    g.roi = 256
    k = fs.FakeKiwiSpec(guider=g, fiber=(400.0, 400.0))
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--radius-px", "24"]
    assert await fs.amain(args, fakes=(g, k, fs.FakeWeather())) == 0
    assert not [c for c in g.calls if c[0] == "roi_size"]


class _LosesStar(fs.FakeGuider):
    """A guider whose star is lost (``state``) at its ``n``-th status read;
    ``start`` brings it back unless ``dead``."""

    def __init__(self, n: int, state: str = "failed", dead: bool = False) -> None:
        super().__init__()
        self.n, self.lose, self.dead = n, state, dead

    async def status(self):
        self.n -= 1
        if self.n == 0:
            self.state = self.lose
        return await super().status()

    async def start(self, **params):
        st = await super().start(**params)
        if self.dead:
            self.state = "failed"
            raise GuiderError("guider: failed: acquisition failed: no star found")
        return st


async def test_regression_20261215_a_hunted_guider_that_fails_is_restarted_and_the_point_redone(
    tmp_path,
):
    """2026-12-15: T4's guider failed on its fourth star loss mid-hunt and
    the hunt stopped. Its guiding is restarted on the same target, the
    point whose spectrum saw the loss is redone, and the hunt goes on."""
    g = _LosesStar(10, "failed")  # during the 4th point's exposure
    k = fs.FakeKiwiSpec(guider=g, fiber=(400.0, 400.0))
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--radius-px", "16"]
    assert await fs.amain(args, fakes=(g, k, fs.FakeWeather())) == 0
    r = rows(log)
    ev = [x["event"] for x in r]
    [redo] = [x for x in r if x["event"] == "point_redo"]
    assert redo["states"] == ["failed"] and redo["redo"] == 1
    [restarted] = [x for x in r if x["event"] == "guide_restarted"]
    assert restarted["state"] == "failed"
    assert ev.index("point_redo") < ev.index("guide_restarted")
    # Every point logged once, the redone one after its restart.
    points = [x for x in r if x["event"] == "point"]
    n = len(fs.hunt_points(8.0, 16.0, 0.265))
    assert [x["index"] for x in points] == list(range(n))
    again = next(x for x in points if x["index"] == redo["index"])
    assert r.index(again) > ev.index("guide_restarted")
    assert (again["dx_px"], again["dy_px"]) == (redo["dx_px"], redo["dy_px"])
    assert again["guide"]["all_guiding"]
    assert [c[0] for c in g.calls].count("start") == 1
    # The redone point's setpoint was put back after the restart.
    i = max(j for j, c in enumerate(g.calls) if c[0] == "start")
    assert g.calls[i + 1] == ("fiber_offset", (redo["dx_px"], redo["dy_px"]))
    assert ev[-1] == "end"


async def test_a_hunted_guider_that_cannot_be_restarted_stops_the_sweep_at_zero(tmp_path):
    g = _LosesStar(10, "failed", dead=True)
    k = fs.FakeKiwiSpec(guider=g, fiber=(400.0, 400.0))
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--radius-px", "16"]
    args += ["--guide-restarts", "2"]
    assert await fs.amain(args, fakes=(g, k, fs.FakeWeather())) == 2
    r = rows(log)
    assert len([x for x in r if x["event"] == "guide_restart_failed"]) == 2
    [stop] = [x for x in r if x["event"] == "stopped"]
    assert "2 restarts did not guide" in stop["why"]
    assert any(x["event"] == "zeroed" for x in r) and g.offset == (0.0, 0.0)


async def test_regression_20261215_a_partner_that_is_not_guiding_is_restarted(tmp_path):
    """2026-12-15: T1 lost its star at +900 um and the partner kept stepping
    focus (its rows after that were sky); its sweep was then dropped. JDE:
    restart the acquisition rather than give up. A partner not guiding is
    restarted (at zero focus offset) and its sweep goes on."""
    g = fs.FakeGuider()
    p = _LosesStar(4, "stopped")
    k = fs.FakeKiwiSpec(guider=g, fiber=(400.0, 400.0))
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--radius-px", "16"]
    args += ["--with-telescope", "T1", "--with-offsets-um", "0,300,-300"]
    assert await fs.amain(args, fakes=(g, k, fs.FakeWeather()), partner=p) == 0
    r = rows(log)
    n = len(fs.hunt_points(8.0, 16.0, 0.265))
    assert len([x for x in r if x["event"] == "point"]) == n
    [restarted] = [x for x in r if x["event"] == "partner_restarted"]
    assert restarted["state"] == "stopped"
    assert not [x for x in r if x["event"] in ("partner_stopped", "partner_not_guiding")]
    # Every exposure has its partner point, cycling through its sweep.
    pps = [x for x in r if x["event"] == "partner_point"]
    assert [x["index"] for x in pps] == list(range(n))
    assert [x["offset_um"] for x in pps][:6] == [0, 300, -300, 0, 300, -300]
    # Restarted at zero focus offset, then stepped to its point.
    i = [c[0] for c in p.calls].index("start")
    assert p.calls[i - 1] == ("focus_offset", 0)
    assert r[-1]["event"] == "end"


async def test_a_partner_that_cannot_be_restarted_does_not_stop_the_hunt(tmp_path):
    g = fs.FakeGuider()
    p = _LosesStar(2, "failed", dead=True)
    k = fs.FakeKiwiSpec(guider=g, fiber=(400.0, 400.0))
    log = tmp_path / "hunt.jsonl"
    args = ["hunt", "--telescope", "T4", "--log", str(log), "--radius-px", "16"]
    args += ["--with-telescope", "T1", "--guide-restarts", "2"]
    assert await fs.amain(args, fakes=(g, k, fs.FakeWeather()), partner=p) == 0
    r = rows(log)
    n = len(fs.hunt_points(8.0, 16.0, 0.265))
    assert len([x for x in r if x["event"] == "point"]) == n
    missed = [x for x in r if x["event"] == "partner_not_guiding"]
    assert len(missed) == n - 1 and all(x["tries"] == 2 for x in missed)
    assert len([x for x in r if x["event"] == "partner_restart_failed"]) == 2 * (n - 1)
    assert r[-1]["event"] == "end"


@pytest.mark.parametrize("sweep", ["focus", "limb"])
async def test_regression_20261216_a_fixed_iodine_stage_does_not_fail_the_first_frame(
    tmp_path, sweep
):
    # 2026-12-16 02:21 UTC: T4's limb hunt asked for the iodine 'out' (the
    # old default); MINERVA's KiwiSpec has the stage fixed 'in' and refused
    # the first frame: the hunt stopped with nothing done. The default is
    # now the service's own (no iodine asked for).
    from robofast.devices.kiwispec_service import KiwiSpecRemote, KiwiSpecServer
    from robofast.devices.kiwispec_sim import KiwiSpecSim, SimConfig
    from tests.core.test_kiwispec import FAST, service_config

    sim = await KiwiSpecSim(SimConfig(**FAST)).start()
    service = await KiwiSpecServer(service_config(sim, flux_source="none", stage_fixed="in")).start(
        status_loop=False
    )
    try:
        spec = KiwiSpecRemote(service.url, client="fiber_sweep/T4")
        log = tmp_path / "s.jsonl"
        if sweep == "focus":
            code = await fs.amain(
                ["focus", "--telescope", "T4", "--log", str(log), "--exptime", "0.2",
                 "--offsets-um", "0", "--settle", "0"],
                fakes=(fs.FakeGuider(), spec, fs.FakeWeather(5.0)),
            )  # fmt: skip
            assert code == 0, rows(log)[-3:]
            assert [x["event"] for x in rows(log)].count("point") == 1
        else:
            from robofast.sites.minerva import fiber_limb as fl

            from .test_fiber_limb import rig

            _, (guider, _fake, weather, mount, ephem, clock) = rig((951.0, 621.0))
            a = fs.parser().parse_args(
                ["limb", "--telescope", "T4", "--log", str(log), "--exptime", "0.2",
                 "--max-steps", "1", "--frame-command", "x", "--limb-settle", "0"]
            )  # fmt: skip
            a.iodine = None if a.iodine == "none" else a.iodine
            hunt = fl.LimbHunt(a, guider, spec, weather, mount, ephem)
            hunt.use_clock(clock)

            async def fetch(file: str):
                return np.zeros((16, 16))

            hunt.fetch = fetch
            await hunt.run()
            r = rows(log)
            assert not [x for x in r if x["event"] == "stopped"], r[-3:]
            assert [x["event"] for x in r].count("limb_step") == 1
        # The old default, asked for explicitly, still fails as it did.
        out = tmp_path / "out.jsonl"
        code = await fs.amain(
            ["focus", "--telescope", "T4", "--log", str(out), "--exptime", "0.2",
             "--offsets-um", "0", "--settle", "0", "--iodine", "out"],
            fakes=(fs.FakeGuider(), spec, fs.FakeWeather(5.0)),
        )  # fmt: skip
        stopped = next(x for x in rows(out) if x["event"] == "stopped")
        assert code == 2 and "stage_fixed" in stopped["why"] and stopped["done"] == 0
    finally:
        await service.stop()
        await sim.stop()
