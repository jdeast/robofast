"""Acquisition pointing samples: measured on every guider acquisition, never
applied (docs/pointing_model.md, "Acquisition samples").

The guider's first acquisition frame of each start says where the target
star landed relative to the guide target pixel (the fiber) and the mount
move that puts it there. That is a pointing measurement for the *fiber*
reference point, taken on every target, for free. This module

* turns the guider's sample (:meth:`robofast.guider.loop.GuideLoop` status
  ``acquisition_sample``) into a :class:`robofast.pointmodel.Sample` with
  ``source="acquisition"`` (:func:`sample_from_guider`);
* back-fills samples from guider and sequencer logs (:func:`parse_logs`),
  for nights before the guider recorded them;
* fits the corrections with competing models (:func:`compare`), to test
  whether the jitter follows the rotator / Nasmyth field rotation:

  - ``constant``: a fixed offset in altitude and azimuth (2 parameters;
    what ``sky_pa.pointing_offset`` assumes);
  - ``pixel``: a fixed offset on the guide camera, carried to the sky by
    each sample's sky PA (2; needs the sky PA, i.e. the rotator angle);
  - ``rotating``: a fixed offset plus a vector turning with
    ``phi = s_e * elevation + s_r * rotator`` (4; the reference pixel off
    the rotator / Nasmyth axis: a point a distance ``r`` from the axis
    traces a circle of radius ``r * plate_scale`` on the sky as ``phi``
    turns). The signs ``s_e``, ``s_r`` in {-1, 0, +1} are fitted too (the
    best of the combinations is reported; ``s_r`` is 0 when the rotator
    angle is unknown) -- the convention is whatever the data say;
  - ``tpoint``: alt-az TPOINT terms (:mod:`robofast.pointing`), as many as
    the number of samples can carry.

  Each model's rms and its leave-one-out rms (the honest one with few
  samples) are reported, after a robust rejection of outliers (a wrong
  star, a mount that had lost its controller).

The correction is in TPOINT's sense, mount minus true: what has to be
added to the commanded position for the fiber to land on the target,
including a ``pointing_offset`` the guider already put on.

    python -m robofast.acqpointing backfill --guider-log guider-t4.log \\
        --seq-log seq-aqawan2.log --telescope t4 --latitude LAT --longitude LON \\
        [--out samples.jsonl]
    python -m robofast.acqpointing fit --samples samples.jsonl --latitude LAT [--telescope t4]
"""

from __future__ import annotations

import argparse
import ast
import itertools
import json
import math
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from robofast.pointing import basis, hadec_to_altaz
from robofast.pointmodel import Sample

__all__ = [
    "AcqPoint",
    "compare",
    "parse_logs",
    "points_from_samples",
    "sample_from_guider",
    "usable",
]


def gmst_deg(t: datetime) -> float:
    """Greenwich mean sidereal time (deg) at UTC ``t`` (IAU 1982, < 0.1 s)."""
    j2000 = datetime(2000, 1, 1, 12, tzinfo=UTC)
    d = (t - j2000).total_seconds() / 86400.0
    return (280.46061837 + 360.98564736629 * d) % 360.0


def _offset_radec(ra: float, dec: float, east: float, north: float) -> tuple[float, float]:
    """(ra, dec) deg moved by (east, north) arcsec on the sky."""
    cosd = max(1e-6, math.cos(math.radians(dec)))
    return (ra + east / 3600.0 / cosd) % 360.0, dec + north / 3600.0


def sample_from_guider(
    d: dict[str, Any],
    telescope: str,
    *,
    port: str | None = None,
    latitude: float | None = None,
) -> Sample | None:
    """The guider's ``acquisition_sample`` as a pointing sample (None if it
    cannot be one: no live sky PA, no arcsec correction)."""
    sp = d.get("sky_pa") or {}
    move = d.get("correction")
    if not move or d.get("correction_units") != "arcsec" or "ha" not in sp or "ra" not in sp:
        return None
    lat = sp.get("lat", latitude)
    if lat is None:
        return None
    lat = float(lat)
    lst = (float(sp["ra"]) + float(sp["ha"])) * 15.0 % 360.0
    target = d.get("target_radec")
    if target:
        tra, tdec = float(target[0]), float(target[1])
    else:  # the mount's own idea of where it is
        tra, tdec = float(sp["ra"]) * 15.0, float(sp["dec"])
    mra, mdec = _mount_with_offset(tra, tdec, lst, lat, d.get("pointing_offset_altaz"))
    true_ra, true_dec = _offset_radec(tra, tdec, -float(move[0]), -float(move[1]))
    extra = {k: v for k, v in d.items() if k not in ("when",)}
    return Sample(
        str(d.get("when") or datetime.now(UTC).isoformat(timespec="seconds")),
        telescope,
        port if port is not None else d.get("port"),
        lst,
        mra,
        mdec,
        true_ra,
        true_dec,
        "acquisition",
        extra=extra,
    )


def _mount_with_offset(
    ra: float, dec: float, lst: float, lat: float, po: Sequence[float] | None
) -> tuple[float, float]:
    """Where the mount was told to point: the target, plus the guider's
    ``pointing_offset`` ([alt, az on the sky] arcsec) if it was on."""
    if not po:
        return ra, dec
    from robofast.guider.skypa import altaz_offset_to_en

    ha_h = ((lst - ra) / 15.0 + 12.0) % 24.0 - 12.0
    east, north = altaz_offset_to_en(ha_h, dec, lat, float(po[0]), float(po[1]))
    return _offset_radec(ra, dec, east, north)


# -- the points the fits work on --------------------------------------------------------


@dataclass
class AcqPoint:
    """One correction in alt/az (arcsec; ``daz`` on the sky), mount minus
    true, at (``az``, ``alt``) deg; ``rotator`` deg (None: unknown),
    ``skypa`` deg (None: unknown)."""

    when: str
    telescope: str
    az: float
    alt: float
    dalt: float
    daz: float
    rotator: float | None = None
    skypa: float | None = None


def _altaz(ra: float, dec: float, lst: float, lat: float) -> tuple[float, float]:
    az, alt = hadec_to_altaz((lst - ra) % 360.0, dec, lat)
    return float(az), float(alt)


def points_from_samples(
    samples: Iterable[Sample], *, latitude: float | None = None
) -> list[AcqPoint]:
    """The samples' corrections in alt/az. ``latitude`` (deg) for samples
    whose sky PA does not carry it."""
    out = []
    for s in samples:
        extra = getattr(s, "extra", None) or {}
        sp = extra.get("sky_pa") or {}
        lat = sp.get("lat", latitude)
        if lat is None:
            raise ValueError(f"{s.when}: no latitude (pass latitude=)")
        lat = float(lat)
        maz, malt = _altaz(s.mount_ra, s.mount_dec, s.lst, lat)
        taz, talt = _altaz(s.true_ra, s.true_dec, s.lst, lat)
        daz = ((maz - taz + 180.0) % 360.0 - 180.0) * 3600.0 * math.cos(math.radians(talt))
        out.append(
            AcqPoint(
                s.when,
                s.telescope,
                taz,
                talt,
                (malt - talt) * 3600.0,
                daz,
                None if sp.get("rotator") is None else float(sp["rotator"]),
                None if sp.get("skypa") is None else float(sp["skypa"]),
            )
        )
    return out


# -- the models ---------------------------------------------------------------------------


def _rot(phi: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    return np.cos(np.radians(phi)), np.sin(np.radians(phi))


def _design(model: str, pts: Sequence[AcqPoint], **kw: Any) -> np.ndarray:
    """Rows: the dalt equations then the daz equations (2n x k)."""
    n = len(pts)
    alt = np.array([p.alt for p in pts])
    az = np.array([p.az for p in pts])
    one, zero = np.ones(n), np.zeros(n)
    if model == "constant":
        cols = [(one, zero), (zero, one)]
    elif model == "pixel":
        # A fixed camera offset (px, py) seen on the sky at PA p (east,
        # north), then to (alt, az) by the parallactic angle q: on the sky
        # it is rotated by (p - q) from the alt/az frame, up to the sign
        # convention (fitted, as for "rotating").
        sign = kw.get("sign", 1)
        p = np.array([pt.skypa for pt in pts], dtype=float)
        c, s = _rot(sign * p + kw.get("shift", 0.0))
        cols = [(c, s), (-s, c)]
    elif model == "rotating":
        se, sr = kw["s_e"], kw["s_r"]
        rot = np.array([0.0 if p.rotator is None else p.rotator for p in pts])
        c, s = _rot(se * alt + sr * rot)
        cols = [(one, zero), (zero, one), (c, s), (-s, c)]
    elif model == "tpoint":
        cols = []
        for name in kw["terms"]:
            b1, b2 = basis("altaz", name, az, alt, kw["latitude"])
            # basis gives (dA coordinate, dE): dA on the sky is dA cos E.
            cols.append((np.asarray(b2, float), np.asarray(b1, float) * np.cos(np.radians(alt))))
    else:
        raise ValueError(f"unknown model {model!r}")
    return np.array([np.concatenate([a, b]) for a, b in cols]).T


def _y(pts: Sequence[AcqPoint]) -> np.ndarray:
    return np.concatenate([[p.dalt for p in pts], [p.daz for p in pts]])


def _rms2d(resid: np.ndarray) -> float:
    n = resid.size // 2
    return float(np.sqrt(np.mean(resid[:n] ** 2 + resid[n:] ** 2))) if n else math.nan


def _solve(a: np.ndarray, y: np.ndarray) -> np.ndarray:
    coef, *_ = np.linalg.lstsq(a, y, rcond=None)
    return coef


def _loo(a: np.ndarray, y: np.ndarray) -> float:
    """Leave-one-out rms (arcsec, 2-D) of a linear model."""
    n = y.size // 2
    k = a.shape[1]
    if n <= max(1, k // 2):
        return math.nan
    errs = []
    for i in range(n):
        keep = np.ones(2 * n, bool)
        keep[[i, n + i]] = False
        coef = _solve(a[keep], y[keep])
        r = y[[i, n + i]] - a[[i, n + i]] @ coef
        errs.append(r[0] ** 2 + r[1] ** 2)
    return float(math.sqrt(np.mean(errs)))


def _robust(pts: list[AcqPoint], max_pass: int = 3) -> tuple[list[AcqPoint], list[AcqPoint]]:
    """Outliers against the constant model: beyond 5 robust sigma (and 30")."""
    keep, out = list(pts), []
    for _ in range(max_pass):
        if len(keep) < 4:
            break
        y = _y(keep)
        n = len(keep)
        med = np.array([np.median(y[:n]), np.median(y[n:])])
        d = np.hypot(y[:n] - med[0], y[n:] - med[1])
        sigma = 1.4826 * float(np.median(d)) or 1.0
        bad = d > max(5.0 * sigma, 30.0)
        if not bad.any():
            break
        out += [p for p, b in zip(keep, bad, strict=True) if b]
        keep = [p for p, b in zip(keep, bad, strict=True) if not b]
    return keep, out


TPOINT_TERMS = ["IA", "IE", "AN", "AW", "CA", "TF", "NPAE"]


def _select_terms(pts: Sequence[AcqPoint], y: np.ndarray, latitude: float) -> list[str]:
    """IA and IE, then the TPOINT terms that cut the leave-one-out rms by
    5 % or more, one at a time (at most one term per 2.5 samples)."""
    terms = ["IA", "IE"]
    best = _loo(_design("tpoint", pts, terms=terms, latitude=latitude), y)
    while len(terms) < min(len(TPOINT_TERMS), int(len(pts) / 2.5)):
        trial = [
            (_loo(_design("tpoint", pts, terms=[*terms, t], latitude=latitude), y), t)
            for t in TPOINT_TERMS
            if t not in terms
        ]
        trial = [x for x in trial if math.isfinite(x[0])]
        if not trial:
            break
        r, t = min(trial)
        if not r < 0.95 * best:
            break
        terms.append(t)
        best = r
    return terms


def compare(pts: Sequence[AcqPoint], *, latitude: float) -> dict[str, Any]:
    """Every model's fit to ``pts`` (one telescope and port)."""
    kept, rejected = _robust(list(pts))
    res: dict[str, Any] = {"n": len(pts), "used": len(kept), "rejected": len(rejected)}
    if len(kept) < 3:
        res["note"] = "too few samples"
        return res
    y = _y(kept)
    models: dict[str, Any] = {}

    def add(name: str, a: np.ndarray, **info: Any) -> None:
        coef = _solve(a, y)
        models[name] = {
            "params": a.shape[1],
            "rms": round(_rms2d(y - a @ coef), 2),
            "loo_rms": round(_loo(a, y), 2),
            "coef": [round(float(c), 2) for c in coef],
            **info,
        }

    add("constant", _design("constant", kept))
    if all(p.skypa is not None for p in kept):
        best = None
        for sign, shift in itertools.product((1, -1), (0.0, 90.0, 180.0, 270.0)):
            a = _design("pixel", kept, sign=sign, shift=shift)
            r = _rms2d(y - a @ _solve(a, y))
            if best is None or r < best[0]:
                best = (r, sign, shift)
        assert best is not None
        add("pixel", _design("pixel", kept, sign=best[1], shift=best[2]), sign=best[1])
    have_rot = all(p.rotator is not None for p in kept)
    best_rot = None
    for se, sr in itertools.product((1, -1, 0), (1, -1, 0) if have_rot else (0,)):
        if se == 0 and sr == 0:
            continue
        a = _design("rotating", kept, s_e=se, s_r=sr)
        r = _rms2d(y - a @ _solve(a, y))
        if best_rot is None or r < best_rot[0]:
            best_rot = (r, se, sr)
    if best_rot is not None and len(kept) >= 4:
        _, se, sr = best_rot
        a = _design("rotating", kept, s_e=se, s_r=sr)
        coef = _solve(a, y)
        add(
            "rotating",
            a,
            s_e=se,
            s_r=sr,
            radius_arcsec=round(float(math.hypot(coef[2], coef[3])), 1),
        )
    terms = _select_terms(kept, y, latitude)
    add("tpoint", _design("tpoint", kept, terms=terms, latitude=latitude), terms=terms)
    res["models"] = models
    ranked = sorted(
        (m for m in models.items() if math.isfinite(m[1]["loo_rms"])), key=lambda m: m[1]["loo_rms"]
    )
    res["best"] = ranked[0][0] if ranked else None
    res["mean_correction"] = {
        "dalt": round(float(np.mean(y[: len(kept)])), 1),
        "daz": round(float(np.mean(y[len(kept) :])), 1),
    }
    return res


# -- back-filling from logs -----------------------------------------------------------------

_TS = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),(\d{3}) ")
_START = re.compile(r"guider (t\d+): \w+ -> acquiring starting")
_ACQ = re.compile(r"acquire (\d+): star ([\d.]+) px away; mount ([-\d.]+), ([-\d.]+)")
_OFFSET = re.compile(
    r'pointing_offset alt ([-+\d.]+)" az ([-+\d.]+)": mount ([-+\d.]+)" E ([-+\d.]+)" N'
)
_OFFSET_ON = re.compile(r"pointing_offset: already on at this pointing")
_SKYPA = re.compile(r"sky_pa: live sky PA ([-\d.]+) = parang ([-\d.]+) .* rotator ([-\d.]+)")
_GUIDING = re.compile(r"guider (t\d+): acquiring -> (guiding|stopped|failed|idle)")
_ON_TARGET = re.compile(r"on_target (\{.*\})")


def _ts(line: str, utc_offset_h: float) -> datetime | None:
    m = _TS.match(line)
    if not m:
        return None
    t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    return t + timedelta(milliseconds=int(m.group(2))) - timedelta(hours=utc_offset_h)


def parse_logs(
    guider_log: str | Path,
    seq_logs: Sequence[str | Path],
    telescope: str,
    *,
    latitude: float,
    longitude: float,
    utc_offset_h: float = -7.0,
    port: str | None = "fau",
) -> list[Sample]:
    """Samples from a guider's log and its sequencer's timeline (read only).

    The log has the first acquisition frame's distance and the mount move
    (arcsec east, north, from the live sky PA), not the star's pixel or
    the rotator angle; so the samples have no sky PA / rotator (the
    ``pixel`` model and the rotator half of ``rotating`` need the guider's
    own samples). Only acquisitions after the guider's first live sky PA
    line are taken (before it, the mount move was in a fixed calibration's
    frame). Log times are local (``utc_offset_h``, MST -7)."""
    targets: list[tuple[datetime, float, float]] = []
    for path in seq_logs:
        for line in Path(path).read_text(errors="replace").splitlines():
            if "on_target" not in line or f"'telescope': '{telescope}'" not in line:
                continue
            t = _ts(line, utc_offset_h)
            m = _ON_TARGET.search(line)
            if t is None or m is None:
                continue
            try:
                d = ast.literal_eval(m.group(1))
                targets.append((t, float(d["ra"]) * 15.0, float(d["dec"])))
            except (ValueError, SyntaxError, KeyError):
                continue
    targets.sort()
    samples: list[Sample] = []
    live = False
    cur: dict[str, Any] | None = None
    last_offset: dict[str, Any] | None = None

    def finish(outcome: str | None) -> None:
        nonlocal cur
        if cur is not None and cur.get("move") is not None:
            cur["outcome"] = outcome
            s = _backfill_sample(cur, targets, telescope, latitude, longitude, port)
            if s is not None:
                samples.append(s)
        cur = None

    for line in Path(guider_log).read_text(errors="replace").splitlines():
        t = _ts(line, utc_offset_h)
        if t is None:
            continue
        if _SKYPA.search(line):
            live = True
            continue
        m = _START.search(line)
        if m and m.group(1) == telescope:
            finish(None)
            # An offset put on just before (in /start, before 2026-12-11;
            # or by autofocus) counts if it came after this target's slew.
            cur = {"t": t, "offset": None, "prior": last_offset, "move": None} if live else None
            continue
        m = _OFFSET.search(line)
        if m:
            # Also outside an acquisition: autofocus puts it on before the
            # guider starts, which then logs "already on".
            last_offset = {
                "altaz": [float(m.group(1)), float(m.group(2))],
                "en": [float(m.group(3)), float(m.group(4))],
                "t": t,
            }
            if cur is not None:
                cur["offset"] = last_offset
            continue
        if cur is None:
            continue
        if _OFFSET_ON.search(line):
            cur["offset"] = last_offset
            continue
        m = _ACQ.search(line)
        if m and cur["move"] is None:
            cur.update(
                t_acq=t,
                frame_index=int(m.group(1)),
                distance_px=float(m.group(2)),
                move=[float(m.group(3)), float(m.group(4))],
            )
            continue
        m = _GUIDING.search(line)
        if m and m.group(1) == telescope:
            finish(m.group(2))
    finish(None)
    return samples


def _backfill_sample(
    cur: dict[str, Any],
    targets: list[tuple[datetime, float, float]],
    telescope: str,
    latitude: float,
    longitude: float,
    port: str | None,
) -> Sample | None:
    before = [x for x in targets if x[0] <= cur["t"]]
    if not before or (cur["t"] - before[-1][0]).total_seconds() > 1800:
        return None
    t_target, ra, dec = before[-1]
    t = cur.get("t_acq", cur["t"])
    lst = (gmst_deg(t) + longitude) % 360.0
    off = cur.get("offset")
    prior = cur.get("prior")
    if off is None and prior is not None and prior["t"] >= t_target:
        off = prior
    # The guider logged the move it made for the offset (E, N arcsec): the
    # mount was told the target plus that.
    mra, mdec = (ra, dec) if not off else _offset_radec(ra, dec, *off["en"])
    move = cur["move"]
    true_ra, true_dec = _offset_radec(ra, dec, -move[0], -move[1])
    return Sample(
        t.isoformat(timespec="seconds"),
        telescope,
        port,
        lst,
        mra,
        mdec,
        true_ra,
        true_dec,
        "acquisition",
        extra={
            "backfill": True,
            "target_radec": [ra, dec],
            "correction": move,
            "correction_units": "arcsec",
            "pointing_offset_altaz": None if not off else off["altaz"],
            "pointing_offset_en": None if not off else off["en"],
            "distance_px": cur.get("distance_px"),
            "frame_index": cur.get("frame_index"),
            "outcome": cur.get("outcome"),
            "sky_pa": {"lat": latitude},
        },
    )


# -- command line ---------------------------------------------------------------------------


def usable(s: Sample) -> bool:
    """Whether an acquisition ended on a star: guiding (a back-filled one's
    outcome; a live one is only kept once guiding) and converged."""
    e = s.extra or {}
    return e.get("outcome", "guiding") == "guiding" and e.get("converged", True) is not False


def _read_samples(path: str | Path, telescope: str | None) -> list[Sample]:
    out = []
    for line in Path(path).read_text().splitlines():
        try:
            s = Sample.from_dict(json.loads(line))
        except (ValueError, TypeError):
            continue
        if s.source == "acquisition" and (telescope is None or s.telescope == telescope):
            out.append(s)
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m robofast.acqpointing", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backfill", help="samples from guider + sequencer logs")
    b.add_argument("--guider-log", required=True)
    b.add_argument("--seq-log", action="append", required=True)
    b.add_argument("--telescope", required=True)
    b.add_argument("--utc-offset", type=float, default=-7.0, help="log time zone (h)")
    b.add_argument("--latitude", type=float, required=True, help="site latitude (deg)")
    b.add_argument("--longitude", type=float, required=True, help="site longitude (deg, east +)")
    b.add_argument("--out", help="append the samples to this JSONL (default: stdout)")
    b.add_argument("--fit", action="store_true", help="also fit and print the comparison")
    f = sub.add_parser("fit", help="compare the models on acquisition samples (JSONL)")
    f.add_argument("--samples", required=True, action="append")
    f.add_argument("--telescope")
    f.add_argument("--latitude", type=float, required=True, help="site latitude (deg)")
    f.add_argument("--all", action="store_true", help="also acquisitions that never guided")
    a = p.parse_args(argv)
    if a.cmd == "backfill":
        samples = parse_logs(
            a.guider_log,
            a.seq_log,
            a.telescope,
            utc_offset_h=a.utc_offset,
            latitude=a.latitude,
            longitude=a.longitude,
        )
        lines = [json.dumps(s.as_dict()) for s in samples]
        if a.out:
            with open(a.out, "a") as fh:
                fh.writelines(x + "\n" for x in lines)
        elif not a.fit:
            print("\n".join(lines))
        if a.fit:
            good = [s for s in samples if usable(s)]
            pts = points_from_samples(good, latitude=a.latitude)
            print(json.dumps(compare(pts, latitude=a.latitude), indent=1))
        return 0
    samples = [s for path in a.samples for s in _read_samples(path, a.telescope)]
    if not a.all:
        samples = [s for s in samples if usable(s)]
    by: dict[tuple[str, str | None], list[Sample]] = {}
    for s in samples:
        by.setdefault((s.telescope, s.port), []).append(s)
    report = {
        f"{t}/{port}": compare(points_from_samples(ss, latitude=a.latitude), latitude=a.latitude)
        for (t, port), ss in sorted(by.items(), key=lambda kv: (kv[0][0], str(kv[0][1])))
    }
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
