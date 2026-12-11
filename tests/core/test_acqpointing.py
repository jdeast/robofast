# ruff: noqa: E501  (verbatim log lines)
"""Acquisition pointing samples (robofast.acqpointing): the sample from the
guider's dict, the model comparison, the log back-fill."""

from __future__ import annotations

import json
import math

import numpy as np

from robofast.acqpointing import (
    AcqPoint,
    compare,
    main,
    parse_logs,
    points_from_samples,
    sample_from_guider,
    usable,
)
from robofast.pointing import basis
from robofast.pointmodel import Sample, SampleLog

LAT = 31.68
LON = -110.9


def _points(n, fn, *, seed=1, noise=1.0, rotator=True):
    rng = np.random.default_rng(seed)
    pts = []
    for i in range(n):
        az, alt = rng.uniform(0, 360), rng.uniform(25, 75)
        rot = rng.uniform(0, 360) if rotator else None
        dalt, daz = fn(az, alt, rot)
        pts.append(
            AcqPoint(
                f"t{i}",
                "t4",
                az,
                alt,
                dalt + rng.normal(0, noise),
                daz + rng.normal(0, noise),
                rot,
                None,
            )
        )
    return pts


def _turning(c, r, se, sr):
    def fn(az, alt, rot):
        phi = math.radians(se * alt + sr * (rot or 0.0))
        return (
            c[0] + r[0] * math.cos(phi) - r[1] * math.sin(phi),
            c[1] + r[0] * math.sin(phi) + r[1] * math.cos(phi),
        )

    return fn


def test_the_rotating_model_recovers_an_offset_off_the_rotator_axis():
    # The fiber 40" (on the sky) off the rotator axis, turning with
    # rotator - elevation; plus a fixed 20", -30".
    pts = _points(20, _turning((20.0, -30.0), (40.0, 0.0), -1, 1))
    r = compare(pts, latitude=LAT)
    rot = r["models"]["rotating"]
    assert r["best"] == "rotating"
    assert (rot["s_e"], rot["s_r"]) == (-1, 1)
    assert abs(rot["radius_arcsec"] - 40.0) < 2.0
    assert abs(rot["coef"][0] - 20.0) < 2.0 and abs(rot["coef"][1] + 30.0) < 2.0
    assert rot["loo_rms"] < 2.0 < 20.0 < r["models"]["constant"]["rms"]


def test_without_rotator_angles_the_rotating_model_uses_elevation_only():
    pts = _points(15, _turning((0.0, 0.0), (30.0, 10.0), 1, 0), rotator=False)
    r = compare(pts, latitude=LAT)
    rot = r["models"]["rotating"]
    assert (rot["s_e"], rot["s_r"]) == (1, 0)
    assert abs(rot["radius_arcsec"] - math.hypot(30.0, 10.0)) < 2.0


def test_a_constant_offset_is_the_constant_model_and_outliers_are_rejected():
    pts = _points(12, lambda az, alt, rot: (-360.0, -113.0), noise=3.0)
    pts[3].dalt += 400.0  # a wrong star
    r = compare(pts, latitude=LAT)
    assert r["rejected"] == 1 and r["used"] == 11
    assert r["best"] == "constant"
    c = r["models"]["constant"]["coef"]
    assert abs(c[0] + 360.0) < 3.0 and abs(c[1] + 113.0) < 3.0


def test_tpoint_terms_are_found_for_a_tilted_azimuth_axis():
    def tilt(az, alt, rot):
        b1n, b2n = basis("altaz", "AN", az, alt, LAT)
        b1w, b2w = basis("altaz", "AW", az, alt, LAT)
        da = -30.0 * float(b1n) - 40.0 * float(b1w)
        de = -30.0 * float(b2n) - 40.0 * float(b2w) - 70.0
        return de, da * math.cos(math.radians(alt))

    r = compare(_points(14, tilt), latitude=LAT)
    tp = r["models"]["tpoint"]
    assert r["best"] == "tpoint"
    assert {"AN", "AW"} <= set(tp["terms"])
    assert tp["loo_rms"] < 3.0


def _guider_sample(move, offset=None):
    return {
        "when": "2026-12-11T09:05:46+00:00",
        "scope": "t2",
        "star_px": [800.0, 640.0],
        "target_px": [879.0, 675.0],
        "offset_px": [79.0, 35.0],
        "plate_scale": 0.265,
        "correction": list(move),
        "correction_units": "arcsec",
        "sky_pa": {
            "ra": 9.5,
            "dec": 51.7,
            "ha": -1.2,
            "lat": LAT,
            "parang": -40.0,
            "rotator": 2.0,
            "skypa": 109.4,
        },
        "port": "fau",
        "target_radec": [9.5 * 15.0, 51.7],
        "pointing_offset_altaz": offset,
        "rotator_offset": 151.377,
        "converged": True,
        "iterations": 2,
    }


def test_the_guider_sample_is_mount_minus_true_with_the_pointing_offset():
    s = sample_from_guider(_guider_sample([0.0, 0.0], [-361.4, -113.1]), "t2")
    assert s is not None and s.source == "acquisition" and s.port == "fau"
    assert abs(s.lst - (9.5 - 1.2) * 15.0) < 1e-9
    (p,) = points_from_samples([s])
    assert abs(p.dalt + 361.4) < 0.5 and abs(p.daz + 113.1) < 0.5
    assert p.rotator == 2.0 and p.skypa == 109.4
    s = sample_from_guider(_guider_sample([30.0, -40.0]), "t2")
    assert abs(s.error_arcsec - 50.0) < 0.05
    assert s.extra["star_px"] == [800.0, 640.0]
    assert sample_from_guider({**_guider_sample([1, 2]), "correction_units": "px"}, "t2") is None


def test_samples_keep_their_extra_through_the_log(tmp_path):
    s = sample_from_guider(_guider_sample([3.0, 4.0]), "t2")
    log_ = SampleLog(tmp_path)
    log_.append(s)
    (back,) = log_.read("t2", "fau")
    assert back.extra["sky_pa"]["rotator"] == 2.0 and back.source == "acquisition"
    assert log_.read("t2", "fau", sources=["run", "frame"]) == []


GUIDER_LOG = """\
2026-12-10 19:00:00,000 INFO robofast.guider.loop: guider t2: stopped -> acquiring starting
2026-12-10 19:00:05,000 INFO robofast.guider.loop: acquire 0: star 300.0 px away; mount 10.00, 20.00
2026-12-10 19:00:09,000 INFO robofast.guider.loop: guider t2: acquiring -> guiding
2026-12-10 19:55:42,309 INFO __main__: sky_pa: live sky PA 162.49 = parang -0.12 + offset 151.38 - rotator 348.77
2026-12-10 22:13:26,576 INFO __main__: pointing_offset alt -361" az -113": mount -234.9" E -297.1" N in 5 move(s)
2026-12-10 22:13:27,000 INFO robofast.guider.loop: guider t2: stopped -> acquiring starting
2026-12-10 22:13:49,000 INFO robofast.guider.loop: acquire 0: star 44.6 px away; mount -3.20, -11.40
2026-12-10 22:13:50,000 INFO robofast.guider.loop: acquire 1: star 4.0 px away; mount -0.20, -1.40
2026-12-10 22:13:55,000 INFO robofast.guider.loop: guider t2: acquiring -> guiding
2026-12-10 22:30:00,000 INFO robofast.guider.loop: guider t2: guiding -> acquiring starting
2026-12-10 22:30:01,000 INFO __main__: pointing_offset: already on at this pointing
2026-12-10 22:30:05,000 INFO robofast.guider.loop: acquire 0: star 20.0 px away; mount 1.00, 2.00
2026-12-10 22:30:09,000 INFO robofast.guider.loop: guider t2: acquiring -> stopped observation ended
"""
SEQ_LOG = """\
2026-12-10 18:59:00,000 INFO robofast.timeline: aqawan1-sequencer: on_target {'gen': 1, 'telescope': 't2', 'ra': 3.0, 'dec': 20.0}
2026-12-10 22:13:20,000 INFO robofast.timeline: aqawan1-sequencer: on_target {'gen': 1, 'telescope': 't1', 'ra': 9.0, 'dec': 10.0}
2026-12-10 22:13:25,000 INFO robofast.timeline: aqawan1-sequencer: on_target {'gen': 1, 'telescope': 't2', 'ra': 5.0, 'dec': 30.0}
"""


def test_back_fill_from_the_logs(tmp_path, capsys):
    g, q = tmp_path / "guider-t2.log", tmp_path / "seq.log"
    g.write_text(GUIDER_LOG)
    q.write_text(SEQ_LOG)
    ss = parse_logs(g, [q], "t2", latitude=LAT, longitude=LON)
    # The first acquisition predates the live sky PA: not taken.
    assert [s.when for s in ss] == ["2026-12-11T05:13:49+00:00", "2026-12-11T05:30:05+00:00"]
    a, b = ss
    assert a.extra["correction"] == [-3.2, -11.4] and a.extra["frame_index"] == 0
    assert a.extra["target_radec"] == [75.0, 30.0]
    # The offset put on just before the start, and "already on" after.
    assert a.extra["pointing_offset_en"] == [-234.9, -297.1]
    assert b.extra["pointing_offset_en"] == [-234.9, -297.1]
    assert usable(a) and not usable(b)
    assert abs(a.mount_ra - (75.0 - 234.9 / 3600.0 / math.cos(math.radians(30.0)))) < 1e-9
    out = tmp_path / "s.jsonl"
    assert main(["backfill", "--guider-log", str(g), "--seq-log", str(q), "--telescope", "t2",
                 "--latitude", str(LAT), "--longitude", str(LON), "--out", str(out)]) == 0  # fmt: skip
    assert len(out.read_text().splitlines()) == 2
    assert main(["fit", "--samples", str(out), "--latitude", str(LAT)]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["t2/fau"]["n"] == 1 and rep["t2/fau"]["note"] == "too few samples"


def test_samples_round_trip_without_extra():
    s = Sample("2026-12-11T00:00:00", "t1", None, 10.0, 1.0, 2.0, 1.0, 2.0)
    assert Sample.from_dict(json.loads(json.dumps(s.as_dict()))) == s
