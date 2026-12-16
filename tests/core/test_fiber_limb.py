"""The Moon-limb fiber finder (``fiber_sweep limb``,
robofast.sites.minerva.fiber_limb) against its fakes: the limb fit, the
light classes and the feasible region, the whole hunt with the Moon
drifting and the mount jittering, its refusals, its slews through the
sequencer's manual channel, and the guider's ``/snapshot``."""

from __future__ import annotations

import asyncio
import itertools
import json
import math
from datetime import UTC, datetime
from pathlib import Path

import httpx
import numpy as np
import pytest

from robofast.frameview import decode_array
from robofast.guider.service import GuiderRemote, GuiderService
from robofast.sites.minerva import fiber_limb as fl
from robofast.sites.minerva import fiber_sweep as fs

from .test_guider_loop import _service_config

T0 = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
#: T4's FAU frames of the Moon's limb, 2026-12-16 (0.05 s, binned 4,
#: in units of 100 ADU): steps 0, 2, 6, 8 and 11 of its limb hunt.
T4_FRAMES = Path(__file__).parent / "data" / "fau_moon_limb_t4_20261216.npz"
#: The Moon's radius on T4's FAU then (915.6" at 0.265"/px).
T4_RADIUS_PX = 915.6 / 0.265
CONFIGURED = (879.0, 675.0)


def rows(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def rig(fiber, *, seed=2, alt=50.0, jitter=8.0, parity=-1, state="idle"):
    """The fakes: a Moon drifting 2 FAU px/s (0.53"/s) off a sidereal mount."""
    clock = fl.VirtualClock(T0)
    ephem = fl.LinearMoon(T0, rate=(0.45, 0.28), alt=alt)
    sky = fl.FakeMoonSky(clock, ephem, fiber=fiber, seed=seed, jitter=jitter, parity=parity)
    guider = fl.FakeLimbGuider(sky, state=state)
    spec = fl.FakeMoonKiwiSpec(sky)
    mount = fl.FakeMount(sky)
    return sky, (guider, spec, fs.FakeWeather(5.0), mount, ephem, clock)


def limb_args(log, *extra):
    return [
        "limb", "--telescope", "T4", "--log", str(log), "--frame-command", "fetch {file}",
        "--trace-frame", "trace", "--exptime", "2", "--max-steps", "20", *extra,
    ]  # fmt: skip


async def test_regression_20261215_a_moon_limb_hunt_finds_a_fiber_far_from_its_configured_pixel(
    tmp_path,
):
    # T4's fiber was not within 45 px of its configured pixel (the star grid
    # hunt, 2026-12-15); the limb hunt finds one 90 px away, anywhere in the
    # field, with the Moon drifting 2 px/s and 8 px of pointing jitter.
    hidden = (CONFIGURED[0] + 72.0, CONFIGURED[1] - 54.0)
    assert math.hypot(hidden[0] - CONFIGURED[0], hidden[1] - CONFIGURED[1]) == 90.0
    _, fakes = rig(hidden)
    _, spec, _, mount, _, _ = fakes
    log = tmp_path / "limb.jsonl"
    code = await fs.amain(limb_args(log), limb=fakes)
    r = rows(log)
    end = [x for x in r if x["event"] in ("found", "estimate")][-1]
    assert code == 0 and end["event"] == "found"
    assert end["steps"] <= 20
    assert math.hypot(end["x"] - hidden[0], end["y"] - hidden[1]) <= 3.0
    assert math.hypot(end["dx"] - 72.0, end["dy"] + 54.0) <= 3.0
    # Found by the 2-sigma rule, or by a small region that stopped shrinking.
    rule = next(x for x in r if x["event"] == "found_rule")
    assert 2.0 * max(end["sx"], end["sy"]) <= (3.0 if "sigma" in rule["why"] else 4.0)
    steps = [x for x in r if x["event"] == "limb_step"]
    assert len(steps) == end["steps"] == len(mount.calls) == len(spec.frames)
    # Short spectra of this telescope alone, named fibhunt-T4 (OBJECT and file name).
    assert {f["exptime"] for f in spec.frames} == {2.0}
    assert all(f["telescopes"] == ["T4"] for f in spec.frames)
    assert {f["object"] for f in spec.frames} == {"fibhunt-T4"}
    assert spec.frames[3]["header"]["telescopes"]["T4"]["limb_step"] == 3
    # Lit, dark (and maybe straddling) steps; the sky->FAU mapping learnt
    # (the fake's FAU is mirrored: the guider's parity hint was wrong).
    classes = [x for x in r if x["event"] == "limb_estimate"][-1]["classes"]
    assert {"lit", "dark"} <= set(classes)
    assert steps[-1]["mapping"]["parity"] == -1
    assert abs(((steps[-1]["mapping"]["theta"] - 103.0 + 180) % 360) - 180) < 1.0
    # Every step re-slews near the Moon, never far from it.
    for s in steps:
        assert math.hypot(*s["offset_arcsec"]) < 1300.0
        assert s["fau"] and s["fau"][0]["kind"] in ("limb", "edge", "none")
    assert r[-1]["event"] == "end"


async def test_a_straddle_puts_the_fiber_on_the_edge():
    # A frame lit left of x = 500 (detector px), a 4 px ramp.
    h, w, b = 100, 400, 2
    x = (np.arange(w) + 0.5) * b - 0.5
    img = np.tile(300.0 + 2.0e4 * np.clip(0.5 + (500.0 - x) / 4.0, 0, 1), (h, 1))
    fr = fl.FauFrame(img, 0, 0, b, 0.05, T0)
    limb = fl.analyse(fr, radius_px=3400.0)
    assert limb.kind in ("limb", "edge")
    assert limb.normal[0] == pytest.approx(1.0, abs=0.02)  # lit -> dark: +x
    assert limb.point[0] == pytest.approx(500.0, abs=1.5)

    # The fiber's throughput and the trace's dark level come from a step
    # with the limb at x = 750 (lit) and one with it at x = 250 (dark).
    def edge_at(x_edge: float) -> fl.FauFrame:
        im = np.tile(300.0 + 2.0e4 * np.clip(0.5 + (x_edge - x) / 4.0, 0, 1), (h, 1))
        return fl.FauFrame(im, 0, 0, b, 0.05, T0)

    lit, dark = edge_at(750.0), edge_at(250.0)

    def region(*lights: float) -> tuple[float, float]:
        f = fl.Feasible(fr)
        steps = [(dark, 6.0e4), (lit, 1.0e6), *((fr, v) for v in lights)]
        for i, (frame, v) in enumerate(steps):
            lm = fl.analyse(frame, radius_px=3400.0)
            f.constraints.append(f.constraint(i, v, frame, lm, np.zeros(2), fiber_radius=3.0))
        reg, _ = f.region()
        xs = f.X[reg]
        return float(xs.min()), float(xs.max())

    # One straddle rules out the dark side; with the light's own scatter
    # (--light-scatter: the throughput varies) the lit side needs two.
    assert region(5.3e5)[1] < 510.0
    lo, hi = region(5.3e5, 5.0e5)
    assert 490.0 < lo and hi < 510.0  # the edge, and nowhere else
    assert region(1.0e6)[1] < 505.0
    assert region(6.0e4)[0] > 495.0
    # The light: darkest dark, brightest lit, between is a straddle.
    classes, levels = fl.classify([6.1e4, 3.0e5, 1.8e5, 2.6e5, 6.3e4])
    assert classes == ["dark", "lit", "straddle", "lit", "dark"]
    assert levels["contrast"] == pytest.approx(2.39e5)
    fracs = fl.light_fractions([6.1e4, 3.0e5, 1.8e5], classes[:3], levels, 1.0e5)
    assert fracs[2] == pytest.approx(0.498, abs=0.01)
    # Too little contrast: all dark (or all lit over --lit-min).
    assert fl.classify([6.0e4, 6.3e4])[0] == ["dark", "dark"]
    assert fl.classify([3.0e5, 3.1e5])[0] == ["lit", "lit"]


async def test_the_limb_fit_is_right_on_a_saturated_disc():
    sky, (guider, *_rest, clock) = rig((900.0, 600.0))
    sky.pointing = fl.place_at(sky.ephem.at(T0), 900.0 * fl.unit_pa(250.0 + 20.0))
    doc = await guider.snapshot(2.0, max_side=1024)  # 4e5 ADU/s x 2 s: far over 65535
    fr = fl.FauFrame.from_doc(doc, T0)
    assert float((fr.img >= 65535.0).mean()) > 0.2
    R = 900.0 / 0.265
    limb = fl.analyse(fr, R)
    assert limb.kind == "limb" and limb.saturated > 0.9
    truth = sky.centre(fr.utc_mid)
    # The edge is where the light falls to half the saturation level: out
    # by under 2 px for this ramp; the centre is that far along the normal.
    d = math.hypot(*(limb.point - truth)) - R
    assert abs(d) < 2.5
    assert np.hypot(*(limb.centre - truth)) < 8.0
    u = (limb.point - truth) / np.hypot(*(limb.point - truth))
    assert float(np.dot(u, limb.normal)) > math.cos(math.radians(1.0))
    # The hunt shortens the next FAU exposure.
    a = fs.parser().parse_args(limb_args("x.jsonl", "--fau-exptime", "2"))
    hunt = fl.LimbHunt(a, guider, None, None, None, sky.ephem)
    hunt.use_clock(clock)
    await hunt.snapshot()
    assert hunt.fau_exp == 0.5


@pytest.mark.parametrize("why", ["moon_low", "guiding"])
async def test_the_limb_hunt_refuses_with_the_moon_low_or_the_guider_guiding(tmp_path, why):
    _, fakes = rig((900.0, 600.0), alt=15.0 if why == "moon_low" else 50.0,
                   state="guiding" if why == "guiding" else "idle")  # fmt: skip
    log = tmp_path / "l.jsonl"
    assert await fs.amain(limb_args(log), limb=fakes) == 3
    refused = [x for x in rows(log) if x["event"] == "refused"]
    assert refused and ("deg, under 20" in refused[0]["why"] or "guiding" in refused[0]["why"])
    assert fakes[3].calls == [] and fakes[1].frames == []  # nothing moved, nothing exposed


async def test_the_limb_hunt_stops_when_the_moon_sets(tmp_path):
    _, fakes = rig((900.0, 600.0))
    ephem = fakes[4]
    at = ephem.at

    def setting(when):  # under 20 deg from the third step on
        m = at(when)
        late = (when - T0).total_seconds() > 60.0
        return fl.MoonState(m.when, m.ra_h, m.dec, m.radius, m.bright_pa, m.illuminated,
                            15.0 if late else 50.0, m.az)  # fmt: skip

    ephem.at = setting
    log = tmp_path / "l.jsonl"
    assert await fs.amain(limb_args(log), limb=fakes) == 2
    stopped = next(x for x in rows(log) if x["event"] == "stopped")
    assert "under 20" in stopped["why"] and 0 < stopped["done"] < 5


def test_the_command_line_dry_run_prints_the_first_placement(tmp_path, capsys):
    log = tmp_path / "dry.jsonl"
    code = fs.main(
        ["limb", "--telescope", "T4", "--log", str(log), "--dry-run",
         "--at", "2026-12-16T00:00:00", "--max-steps", "8"]
    )  # fmt: skip
    out = capsys.readouterr().out
    assert "first placement" in out and "'alt': 50.7" in out
    assert code in (0, 4)  # rehearsed against fakes: nothing was contacted
    assert any(x["event"] == "limb_step" for x in rows(log))
    late = fs.main(
        ["limb", "--telescope", "T4", "--log", str(log), "--dry-run",
         "--at", "2026-12-16T08:00:00"]
    )  # fmt: skip
    assert late == 3 and "refused" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        fs.main(["limb", "--telescope", "T4", "--log", str(log), "--exptime", "30", "--dry-run"])


async def test_the_limb_hunt_slews_only_through_the_manual_channel(tmp_path):
    control = tmp_path / "control"
    m = fl.ManualMount(str(control), "t4", "tester", timeout=5.0, poll=0.01)

    async def sequencer(ok: bool) -> None:
        # The sequencer: pick the command up, answer in holds.json.
        while not list((control / "inbox").glob("*.json")):
            await asyncio.sleep(0.01)
        (path,) = list((control / "inbox").glob("*.json"))
        cmd = json.loads(path.read_text())
        path.unlink()
        assert cmd["action"] == "command" and cmd["telescopes"] == ["t4"]
        assert cmd["manual"] == {"op": "slew", "ra_hours": 22.5, "dec_deg": -7.25}
        res = {"id": cmd["id"], "ok": ok, "op": "slew"}
        if not ok:
            res["error"] = "the enclosure is not open yet"
        (control / "holds.json").write_text(json.dumps({"manual": {"t4": {"results": [res]}}}))

    task = asyncio.create_task(sequencer(True))
    r = await m.slew(22.5, -7.25)
    await task
    assert r["ok"]
    task = asyncio.create_task(sequencer(False))
    with pytest.raises(fs.SweepStopped, match="not open"):
        await m.slew(22.5, -7.25)
    await task


async def test_the_guider_takes_a_snapshot_only_when_not_guiding(tmp_path):
    svc = await GuiderService(_service_config(tmp_path / "g", calibrations={})).start()
    remote = GuiderRemote(svc.url, scope="t2")
    try:
        doc = await remote.snapshot(0.01, max_side=256)
        w, h = svc.guider.camera.sensor
        assert doc["roi"] == {"x": 0, "y": 0, "width": w, "height": h}
        assert doc["sensor"] == [w, h] and doc["exposure"] == 0.01 and doc["utc_end"]
        img = decode_array(doc)
        assert max(img.shape) <= 256 and img.shape[1] == w // doc["binning"]
        fr = fl.FauFrame.from_doc(doc, T0)
        assert fr.b == doc["binning"] and fr.utc_mid.tzinfo is not None
        async with httpx.AsyncClient(base_url=svc.url, trust_env=False, timeout=30) as http:
            r = await http.get("/snapshot?exposure=0.01&x=10&y=20&width=64&height=32&max=64")
            assert r.status_code == 200
            assert r.json()["roi"] == {"x": 10, "y": 20, "width": 64, "height": 32}
            bad = await http.post("/snapshot", json={"x": w - 2, "width": 64})
            assert bad.status_code == 400
            # While the guide loop runs: refused, guiding untouched.
            svc.guider._task = asyncio.create_task(asyncio.sleep(30))
            try:
                r = await http.post("/snapshot", json={"exposure": 0.01})
                assert r.status_code == 409 and "guiding" in r.json()["error"]
            finally:
                svc.guider._task.cancel()
                svc.guider._task = None
    finally:
        await svc.stop()


async def test_a_far_pointing_error_is_searched_out_before_the_hunt(tmp_path):
    # T4 points 900 px off along the bright limb's normal: the first FAU
    # frame is all sky. The hunt steps in until it sees the limb, then hunts.
    hidden = (CONFIGURED[0] + 72.0, CONFIGURED[1] - 54.0)
    sky, fakes = rig(hidden)
    v = sky.J @ fl.unit_pa(sky.ephem.bright_pa)
    sky.perr = -900.0 * v / np.hypot(*v)  # the limb 900 px off, the field beyond it
    log = tmp_path / "far.jsonl"
    code = await fs.amain(limb_args(log, "--max-steps", "30"), limb=fakes)
    steps = [x for x in rows(log) if x["event"] == "limb_step"]
    assert steps[0]["fau"][0]["kind"] == "none" and steps[0]["fau"][0]["lit_fraction"] == 0.0
    assert "searching" in steps[1]["why"] and steps[1]["fau"][0]["kind"] == "limb"
    end = [x for x in rows(log) if x["event"] in ("found", "estimate")][-1]
    assert code == 0 and math.hypot(end["x"] - hidden[0], end["y"] - hidden[1]) <= 3.0


def test_regression_20261215_the_documented_dry_run_runs(tmp_path, capsys):
    # The dry run with the real arguments, as documented: the trace frame's
    # name (not a job of the fake spectrograph) crashed its fake fetch.
    log = tmp_path / "limb_T4.jsonl"
    code = fs.main(
        ["limb", "--telescope", "T4", "--mount-name", "t4",
         "--control-dir", str(tmp_path / "control"), "--guider", "http://127.0.0.1:8144",
         "--kiwispec", "http://127.0.0.1:8130", "--weather", "127.0.0.1:11111",
         "--frame-command", "kiwiframe.sh {file}",
         "--trace-frame", "n20261214.daysky_T4_test2.0048.fits", "--light-adu", "5",
         "--exptime", "2", "--max-steps", "20", "--log", str(log),
         "--dry-run", "--at", "2026-12-16T01:00:00"]
    )  # fmt: skip
    out = capsys.readouterr().out
    assert "first placement" in out and code in (0, 4)
    r = rows(log)
    assert any(x.get("trace_frame") == "n20261214.daysky_T4_test2.0048.fits" for x in r)
    assert any(x["event"] in ("found", "estimate") for x in r)
    assert not (tmp_path / "control").exists()  # nothing was sent


def test_a_trace_frame_lit_through_two_fibers_gives_one_fibers_traces():
    # T1 and T2 have no daylight frame of their own: a frame lit through
    # both (T2's traces 15 raw rows above T1's, n20261212.HD177329.0003)
    # gives either with --trace-offset.
    rng = np.random.default_rng(3)
    img = 512.0 + rng.normal(0.0, 1.0, (200, 120))
    t2_rows, t1_rows = np.arange(10, 190, 19), np.arange(10, 190, 19) + 4
    img[t2_rows, 5:115] += 800.0
    img[t1_rows, 5:115] += 300.0
    t1 = fl.pair_trace(img, -15.0)
    t2 = fl.pair_trace(img, +15.0)
    assert t1[t1_rows, 60].all() and not t1[t2_rows, 60].any()
    assert t2[t2_rows, 60].all() and not t2[t1_rows, 60].any()
    # The light counted on T1's traces is T1's alone.
    lit_t1 = img.copy()
    lit_t1[t1_rows, 5:115] += 50.0
    assert fs.excess(lit_t1, mask=~t1, floor=5.0) > 0.9 * 50.0 * 16 * 110 * len(t1_rows)
    # T2 observing meanwhile: its light is not counted on T1's traces.
    t2_only = 512.0 + rng.normal(0.0, 1.0, img.shape)
    t2_only[t2_rows, 5:115] += 800.0
    assert fs.excess(t2_only, mask=~t1, floor=5.0) == 0.0
    assert fs.excess(t2_only, mask=~t2, floor=5.0) > 1.0e6
    with pytest.raises(ValueError):
        fl.pair_trace(img, 1.0)


def test_regression_20261215_a_t1_dry_run_with_a_two_fiber_trace_frame_finds_the_fiber(
    tmp_path, capsys
):
    # T1's dry run with --trace-offset found no partner trace in the fake's
    # one-fiber trace frame: an empty mask, every step dark, no convergence.
    # The fakes now light the trace frame through both fibers, as the real one.
    log = tmp_path / "limb_T1.jsonl"
    code = fs.main(
        ["limb", "--telescope", "T1", "--mount-name", "t1",
         "--control-dir", str(tmp_path / "control"), "--operator", "minerva-hp",
         "--guider", "http://127.0.0.1:8141", "--kiwispec", "http://127.0.0.1:8130",
         "--weather", "127.0.0.1:11111", "--frame-command", "kiwiframe.sh {file}",
         "--trace-frame", "n20261212.HD177329.0003.fits", "--trace-offset=-15",
         "--light-adu", "5", "--exptime", "2", "--max-steps", "20", "--log", str(log),
         "--dry-run", "--at", "2026-12-16T01:40:00"]
    )  # fmt: skip
    r = rows(log)
    mask = next(x for x in r if x["event"] == "mask")
    assert mask["trace_offset"] == -15.0 and mask["on_trace"] > 0.05
    classes = [x for x in r if x["event"] == "limb_estimate"][-1]["classes"]
    assert {"lit", "dark"} <= set(classes)
    end = [x for x in r if x["event"] in ("found", "estimate")][-1]
    assert code == 0 and math.hypot(end["dx"] - 72.0, end["dy"] + 54.0) <= 3.0
    assert not (tmp_path / "control").exists()


async def test_an_empty_trace_mask_refuses_to_start(tmp_path):
    # The real path of that failure: a --trace-offset with no partner trace
    # in the frame leaves no bins to measure; the hunt must not start.
    _, fakes = rig((900.0, 600.0))
    guider, spec, weather, mount, ephem, clock = fakes
    log = tmp_path / "l.jsonl"
    a = fs.parser().parse_args(limb_args(log, "--trace-offset=-15"))
    hunt = fl.LimbHunt(a, guider, spec, weather, mount, ephem)
    hunt.use_clock(clock)
    hunt.fetch = spec.fake_frame  # its trace frame: one fiber only
    assert await hunt.run() == 3
    refused = next(x for x in rows(log) if x["event"] == "refused")
    assert "trace mask" in refused["why"] and "--trace-offset" in refused["why"]
    assert mount.calls == [] and spec.frames == []


async def test_a_trace_that_never_lights_stops_after_the_dark_steps(tmp_path):
    # The limb is seen every step but the trace never lights (the light is
    # not reaching or not measured): stop, don't bisect for 20 steps.
    _, fakes = rig((951.0, 621.0))
    fakes[1].lit_counts = 0.0
    log = tmp_path / "l.jsonl"
    assert await fs.amain(limb_args(log), limb=fakes) == 2
    r = rows(log)
    stopped = next(x for x in r if x["event"] == "stopped")
    assert "no light on the trace in 8 steps" in stopped["why"] and stopped["done"] == 8
    assert len(fakes[3].calls) == 8
    assert all(s["fau"][0]["kind"] == "limb" for s in r if s["event"] == "limb_step")


def test_regression_20261216_t4_mapping_rejects_centres_that_moved_too_far():
    # T4, 2026-12-16 02:22 UTC: two "limb" fits 714" of offset apart whose
    # centres moved 6752 px (2694 px expected at 0.265"/px): the second
    # made the mapping send the field off the Moon. It is rejected now.
    m = fl.Mapping(0.265, 1, np.array([967.5, 607.5]))
    first = m.add(np.array([-846.33, -349.31]), np.array([-343.02, 3552.55]))
    assert not first["rejected"] and m.known
    theta = m.theta
    second = m.add(np.array([-400.96, -907.54]), np.array([1706.44, -2882.86]))
    assert second["rejected"] and second["ratios"][0] == pytest.approx(2.51, abs=0.02)
    assert len(m.samples) == 1 and m.theta == theta
    # Short moves (T4's mount: 0.49-0.75 of the offsets) at one scale: kept,
    # and the scale is measured.
    m = fl.Mapping(0.265, 1, np.array([967.5, 607.5]))
    J = 0.6 * m.J(theta=40.0)
    for o in ([0.0, 0.0], [300.0, 0.0], [0.0, 300.0], [300.0, 300.0]):
        assert not m.add(np.array(o), np.array([900.0, 600.0]) - J @ np.array(o))["rejected"]
    assert m.k == pytest.approx(0.6, abs=0.01) and m.theta == pytest.approx(40.0, abs=0.1)
    m.drop_last()
    assert len(m.samples) == 3


class _OffMount(fl.FakeMount):
    """T4: from the third slew on, the field lands off the Moon."""

    async def slew(self, ra_h, dec):
        r = await super().slew(ra_h, dec)
        if len(self.calls) >= 3:
            self.sky.pointing = (ra_h, dec - 1.0)  # a degree south: all sky
        return r


async def test_regression_20261216_t4_steps_with_no_moon_stop_the_hunt(tmp_path):
    # T4, 2026-12-16: lit, dark, then the field off the Moon (kind none)
    # step after step, the same plan repeated until stopped by hand. Now
    # every such step distrusts the mapping, falls back to the limb on the
    # field centre at another orientation, and after --max-misses it stops.
    sky, fakes = rig((951.0, 621.0))
    fakes = (fakes[0], fakes[1], fakes[2], _OffMount(sky), fakes[4], fakes[5])
    log = tmp_path / "t4.jsonl"
    assert await fs.amain(limb_args(log), limb=fakes) == 2
    r = rows(log)
    steps = [x for x in r if x["event"] == "limb_step"]
    kinds = [s["fau"][0]["kind"] for s in steps]
    assert kinds[:2] == ["limb", "limb"] and kinds[2:] == ["none"] * 4
    misses = [x for x in r if x["event"] == "pointing_miss"]
    assert [x["misses"] for x in misses] == [1, 2, 3, 4]
    assert all(s["pointing_miss"] and not s["constrained"] for s in steps[2:])
    # The mapping's samples dropped, the plans not repeated.
    assert steps[3]["why"] != steps[2]["why"] or steps[3]["psi"] != steps[2]["psi"]
    assert len({round(s["psi"], 1) for s in steps[3:]}) >= 2
    stopped = next(x for x in r if x["event"] == "stopped")
    assert "4 steps in a row found no Moon edge" in stopped["why"] and stopped["done"] == 6
    # Each step's FAU frame is saved for replay.
    saved = np.load(steps[0]["fau_file"])
    assert saved["img"].shape == (608, 968) and list(saved["origin"]) == [0, 0, 2]


class _NeverDone(fl.FakeMoonKiwiSpec):
    def __init__(self, sky):
        super().__init__(sky)
        self.aborts: list[str] = []

    async def job(self, job_id, wait=0.0):
        await self.sky.clock.sleep(min(wait, 1.0))
        return {"id": job_id, "state": "running", "results": []}

    async def abort(self, reason):
        self.aborts.append(reason)
        return {"ended": True}


@pytest.mark.parametrize("sweep", ["limb", "focus"])
async def test_an_interrupted_sweep_aborts_its_spectrum(tmp_path, sweep):
    # 2026-12-16: after a SIGINT, KiwiSpec job 12 (fiber_sweep/T4) kept its
    # lease until its frame ended, 28 s later. Interrupted (Ctrl-C, SIGTERM:
    # the task cancelled), a sweep aborts its spectrum at once.
    sky, fakes = rig((951.0, 621.0))
    spec = _NeverDone(sky)
    log = tmp_path / "i.jsonl"
    if sweep == "limb":
        coro = fs.amain(limb_args(log), limb=(fakes[0], spec, *fakes[2:]))
    else:
        coro = fs.amain(
            ["focus", "--telescope", "T4", "--log", str(log), "--job-timeout", "1e9"],
            fakes=(fs.FakeGuider(), spec, fs.FakeWeather(5.0)),
        )
    task = asyncio.ensure_future(coro)
    for _ in range(10000):
        await asyncio.sleep(0)
        if spec.frames:
            break
    for _ in range(50):
        await asyncio.sleep(0)
    assert spec.frames and not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert spec.aborts == ["fiber sweep interrupted"]


def test_sigterm_cancels_the_sweep(tmp_path, monkeypatch):
    # The command line: SIGTERM cancels the sweep as Ctrl-C does (exit 130).
    import os
    import signal

    async def forever(argv):
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(30)
        return 0

    monkeypatch.setattr(fs, "amain", forever)
    assert fs.main(["limb", "--telescope", "T4", "--log", str(tmp_path / "x")]) == 130


def t4_frame(name: str) -> fl.FauFrame:
    with np.load(T4_FRAMES) as z:
        img = z[name].astype(float) * float(z["scale_adu"])
    return fl.FauFrame(img, 0, 0, 4, 0.05, T0)


@pytest.mark.parametrize("name", ["step00", "step02", "step06", "step08", "step11"])
def test_regression_20261216_a_real_limbs_with_maria_fit_the_moons_radius(name):
    # T4's limb frames: the maria are darker than the half level, and their
    # "edges" across the disc made the circle fits fail (rms 120-320 px) on
    # every frame but one. Only the outermost lit-to-dark transition (the
    # sky connected to the sky) is the edge now, fitted robustly.
    limb = fl.analyse(t4_frame(name), T4_RADIUS_PX)
    assert limb.kind == "limb"
    assert limb.rms < 4.0  # px; one bin
    assert limb.n_edge > 0.9 * 300
    # The free radius agrees with the plate scale (the edge is the limb).
    assert abs(limb.free_radius / T4_RADIUS_PX - 1.0) < 0.1
    # The Moon's ground is lit: no holes where the maria are.
    assert limb.lit[:20, :].all() if name >= "step06" else True


def test_regression_20261216_a_the_limbs_of_steps_6_to_11_move_with_the_moon():
    # Steps 6, 8 and 11 had the same pointing (the repeated plan): the
    # centres move with the Moon's drift, a few px a step, never jump.
    c = [fl.analyse(t4_frame(n), T4_RADIUS_PX).centre for n in ("step06", "step08", "step11")]
    for a, b in itertools.pairwise(c):
        assert 5.0 < math.hypot(*(b - a)) < 60.0


def test_regression_20261216_b_where_the_limb_fell_corrects_the_next_plan():
    # T4's steps 6-11 aimed the limb at y 544 (detector px, normal +y)
    # through (1038, 544); it fell 35-45 px lower every time, the fits
    # failed, nothing moved the mapping and the plan was repeated. The
    # limb's position along the cut's normal now moves c0, so the next
    # plan points where the limb will be.
    aim, normal = np.array([1037.76, 543.83]), np.array([0.03, 1.0]) / math.hypot(0.03, 1.0)
    moon = fl.LinearMoon(T0, rate=(0.45, 0.28)).at(T0)
    for name, lo, hi in (("step06", -50, -30), ("step08", -45, -25), ("step11", -45, -25)):
        fr = t4_frame(name)
        limb = fl.analyse(fr, T4_RADIUS_PX)
        d = fl.limb_offset(fr, limb, aim, normal)
        assert d is not None and lo < d < hi
        # The mapping T4 had then (one sample).
        m = fl.Mapping(0.265, 1, np.array([967.5, 607.5]))
        m.theta, m.c0 = 200.86, np.array([1323.7, 942.8])
        feas = fl.Feasible(fr)
        p1 = fl.plan_cut(moon, m, feas, fl.ANGLES, None, 1e9)
        m.nudge(d * normal)
        p2 = fl.plan_cut(moon, m, feas, fl.ANGLES, None, 1e9)
        assert m.as_json()["nudges"] == 1
        np.testing.assert_allclose(p2.point, p1.point, atol=1e-6)  # the same cut
        # ... from another pointing: the limb lands d px further along.
        np.testing.assert_allclose(m.J() @ (p2.offset - p1.offset), d * normal, atol=1e-6)
    # No transition on the line: no correction.
    blank = fl.FauFrame(np.full((50, 50), 300.0), 0, 0, 4, 0.05, T0)
    assert fl.limb_offset(blank, fl.analyse(blank, 3400.0), aim, normal) is None


def test_a_cut_that_removed_little_is_not_repeated_at_the_same_pa():
    moon = fl.LinearMoon(T0, rate=(0.45, 0.28)).at(T0)
    fr = t4_frame("step08")
    m = fl.Mapping(0.265, 1, np.array([967.5, 607.5]))
    m.theta, m.c0 = 200.86, np.array([1323.7, 942.8])
    feas = fl.Feasible(fr)
    p1 = fl.plan_cut(moon, m, feas, fl.ANGLES, None, 1e9)
    p2 = fl.plan_cut(moon, m, feas, fl.ANGLES, None, 1e9, avoid=p1.psi)
    assert p2.psi != p1.psi and "removed little" in p2.why
    # One angle only: it is used anyway.
    p3 = fl.plan_cut(moon, m, feas, (0.0,), None, 1e9, avoid=moon.bright_pa)
    assert p3.psi == pytest.approx(moon.bright_pa)


async def test_regression_20261216_b_failed_fits_still_cut_the_region_every_step(
    tmp_path, monkeypatch
):
    # T4, 2026-12-16, steps 5-11: a mapping from one limb, c0 55 px off; the
    # fits failed (maria), and the same plan was made 7 times while the
    # region lost slivers. Replayed in the fakes (T4's field rotation, a
    # Moon with maria, every fit failing): the plan changes every step and
    # each cut removes at least 30 % of the region.
    real = fl.analyse

    def failing(*args, **kw):
        limb = real(*args, **kw)
        if limb.kind == "limb":
            limb.kind, limb.centre = "edge", None
        return limb

    monkeypatch.setattr(fl, "analyse", failing)
    clock = fl.VirtualClock(T0)
    ephem = fl.LinearMoon(T0, rate=(0.45, 0.28), alt=50.0)
    sky = fl.FakeMoonSky(
        clock, ephem, fiber=(1041.0, 640.0), seed=2, theta=200.86, parity=1, maria=0.6
    )
    guider, spec, mount = fl.FakeLimbGuider(sky), fl.FakeMoonKiwiSpec(sky), fl.FakeMount(sky)
    log = tmp_path / "l.jsonl"
    a = fs.parser().parse_args(limb_args(log, "--max-steps", "9", "--parity", "1"))
    hunt = fl.LimbHunt(a, guider, spec, fs.FakeWeather(5.0), mount, ephem)
    hunt.use_clock(clock)
    hunt.fetch = fl.fake_fetch(a, spec)
    m = fl.Mapping(0.265, 1, sky.c_field)
    m.theta, m.c0 = 200.86, sky.c_field + sky.perr + np.array([0.0, 55.0])
    hunt.mapping = m
    await hunt.run()
    steps = [x for x in rows(log) if x["event"] == "limb_step"]
    assert len(steps) == 9
    assert all(s["fau"][0]["kind"] == "edge" for s in steps)
    assert sum(s["nudge_px"] is not None for s in steps) >= 5
    for prev, s in itertools.pairwise(steps[1:]):
        moved = math.hypot(*(np.subtract(s["aim_point"], prev["aim_point"])))
        assert s["psi"] != prev["psi"] or moved > 3.0
    for s in steps[1:]:
        assert s["shrink"] >= 0.3, (s["index"], s["shrink"])


async def test_regression_20261216_a_a_moon_with_maria_is_hunted_to_the_fiber(tmp_path):
    # The whole hunt on a Moon whose maria are darker than the half level
    # (T4's frames): every limb fits, and the fiber is found.
    clock = fl.VirtualClock(T0)
    ephem = fl.LinearMoon(T0, rate=(0.45, 0.28), alt=50.0)
    hidden = (951.0, 621.0)
    sky = fl.FakeMoonSky(clock, ephem, fiber=hidden, seed=2, parity=-1, maria=0.6)
    fakes = (
        fl.FakeLimbGuider(sky),
        fl.FakeMoonKiwiSpec(sky),
        fs.FakeWeather(5.0),
        fl.FakeMount(sky),
        ephem,
        clock,
    )
    log = tmp_path / "l.jsonl"
    code = await fs.amain(limb_args(log, "--max-steps", "30"), limb=fakes)
    r = rows(log)
    end = [x for x in r if x["event"] in ("found", "estimate")][-1]
    assert code == 0 and end["event"] == "found"
    assert math.hypot(end["x"] - hidden[0], end["y"] - hidden[1]) <= 3.0
    steps = [x for x in r if x["event"] == "limb_step"]
    assert all(s["fau"][0]["kind"] == "limb" and s["fau"][0]["rms"] < 4.0 for s in steps)


def replay(name: str) -> tuple[list[dict], fl.Feasible]:
    """A real limb hunt's steps (2026-12-16): its FAU frames round the
    fiber (binned 4, 100 ADU units), the lights measured, the drift to each
    spectrum's middle, and each whole frame's sky and lit levels and fit."""
    with np.load(Path(__file__).parent / "data" / name) as z:
        x0, y0, b = (int(v) for v in z["origin"])
        scale = float(z["scale_adu"])
        steps = json.loads(str(z["steps"]))
        frames = {s["index"]: z[f"step{s['index']:02d}"] * scale for s in steps}
    feas = None
    est = []
    for s in steps:
        img = frames[s["index"]]
        fr = fl.FauFrame(img, x0, y0, b, s["exposure"], T0)
        limb = fl.Limb(s["kind"], np.zeros(img.shape, bool), s["sky"], s["level"], 0.0)
        if feas is None:
            feas = fl.Feasible(fr)
        move = np.array(s["move_px"])
        feas.constraints.append(feas.constraint(s["index"], s["light"], fr, limb, move, 3.0))
        est.append(feas.estimate())
    return est, feas


def test_regression_20261216_c_a_brighter_lit_step_does_not_wreck_the_t1_estimate():
    # T1's limb hunt, steps 0-11. Steps 9 and 10 were 1.3-1.5x brighter
    # than any lit step before (another place on the Moon, and the
    # throughput varies): classified against the brightest, every earlier
    # step was rescaled, the misfit went 3 -> 26 and the estimate left the
    # fiber. The light is now fitted as throughput x the Moon's surface
    # brightness under the fiber.
    est, feas = replay("fau_moon_limb_t1_20261216.npz")
    assert len(est) == 12
    # T1's fiber, provisionally: (945, 620) +- 7.
    for e in est[9:]:
        assert math.hypot(e["x"] - 945.0, e["y"] - 620.0) < 10.0
        assert e["misfit"] < 8.0
    assert est[-1]["n_px"] <= 400 and 2.0 * max(est[-1]["sx"], est[-1]["sy"]) < 12.0
    fit = feas.throughput()
    assert fit["A"] > 0 and abs(fit["B"]) < 2.0e4  # the dark steps' level (3-11e3)


def test_regression_20261216_c_a_dimmer_lit_step_is_not_a_straddle_on_t2():
    # T2's limb hunt, steps 0-13. Step 12's light (2.1e6) was a "straddle"
    # only against step 7's maximum (3.7e6): it is what steps 3 and 13 gave
    # fully lit. That straddle put the fiber at (929, 769) and step 13
    # (lit, 2.4e6; the limb at y ~765 with the lit side above) then
    # contradicted it: misfit 2.9 -> 9.8. Fitted with the surface
    # brightness, every step agrees (misfit under 3): the fiber is at
    # x ~ 933-938 and y is not yet known (620-765: the cuts were across x);
    # not found, the region long in y, for the next cut to halve.
    est, _ = replay("fau_moon_limb_t2_20261216.npz")
    assert len(est) == 14
    for e in est[6:]:
        assert e["misfit"] < 3.0
    last = est[-1]
    assert abs(last["x"] - 935.0) < 8.0 and 600.0 < last["y"] < 770.0
    assert last["sy"] > 3.0 * last["sx"]  # long in y: not found
