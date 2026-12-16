"""The Moon-limb fiber finder: ``fiber_sweep limb`` (JDE 2026-12-15).

Finds a fiber whose pixel on the FAU guide camera is unknown, anywhere in
the FAU field, in ~10-20 spectra, using the Moon's bright limb as a moving
half-plane:

1. The telescope is slewed (the sequencer's manual ``slew``, through
   robofast's pointing model) so the Moon's limb crosses the FAU field.
2. One short KiwiSpec spectrum (``--exptime``, 1-3 s) is taken, and FAU
   frames (the guider's ``POST /snapshot``) before, during and after it.
3. The light on the telescope's trace is measured.
4. The FAU frame says how bright the Moon's surface was at every FAU
   pixel (lit side, dark side, the edge, highlands and maria), measured,
   not modelled, so the limb's curvature, the terminator, the Moon's
   drift and pointing errors do not bias it.
5. For a fiber in each pixel, the lights should be one throughput times
   the surface brightness there, plus the trace's dark level: every pixel
   gets the misfit of that fit (robust: one misjudged step does not empty
   the region), and the feasible region is the pixels with the least.
   With lit and dark steps alone it is an intersection of half-planes;
   intermediate light puts the fiber on the edge. The next limb is placed
   to cut the region in half, along its longest direction, from a set of
   limb orientations near the bright limb's midpoint (``--angles``).
6. It stops when the region is under ``--stop-px`` across, or after
   ``--max-steps``, and logs the estimate (centroid, scatter, extent).

The mount tracks sidereal; the Moon drifts ~0.5"/s against it (~2 FAU
px/s). Each step re-slews to the Moon's topocentric place (astropy) at the
expected middle of the spectrum plus the planned offset, and the FAU frame
nearest the spectrum's middle is shifted by the drift the ephemeris
predicts between the two. How the sky maps onto the FAU (rotation,
parity, pointing error) is learnt as it goes: each fitted limb circle (the
Moon's radius tonight over the plate scale; the outermost lit-to-dark
transition only, fitted by RANSAC) gives the Moon's centre in pixels for a
known sky offset. A limb that gives no sample still moves the mapping by
how far along the cut's normal it fell from where it was aimed.

Light classes (logged, and for the stops; the fit does not use them):
``light`` is the trace excess as in the hunt (the trace frame's bins
only); the lowest light seen is dark, the highest lit; a step is lit over
``--lit-frac`` of the way, dark under ``--dark-frac``, else straddle. If
the spread is under ``--min-contrast`` every step is lit if over
``--lit-min``, else dark.

Safety: it moves only the telescope, only with the sequencer's manual
``slew`` (the sequencer checks the manual session, its lease and the open
enclosure), never more than ``--max-offset`` from the Moon's centre; it
refuses to start, and stops, with the Moon under ``--min-moon-alt``
(default 20 deg), and refuses while the guider is guiding. The FAU frames
come from the guider's ``/snapshot`` (which refuses while guiding); the
spectra through the KiwiSpec queue. Nothing else is touched; it ends where
it is (the operator releases the telescope).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from robofast.sites.minerva import fiber_sweep as fs

MOON_RADIUS_KM = 1737.4
#: MINERVA (Mt Hopkins): latitude, longitude east, elevation m.
MINERVA_SITE = (31.680, -110.878, 2316.0)
#: The limb orientations tried (deg from the bright limb's midpoint): the
#: crescent is wide enough there that the terminator stays out of the field.
ANGLES = (-45.0, -22.5, 0.0, 22.5, 45.0)


# -- the Moon ----------------------------------------------------------------------------


@dataclass(frozen=True)
class MoonState:
    when: datetime
    ra_h: float
    dec: float
    #: Angular radius (arcsec, topocentric).
    radius: float
    #: Position angle (deg, east of north) of the bright limb's midpoint.
    bright_pa: float
    #: Illuminated fraction (0..1).
    illuminated: float
    alt: float
    az: float

    def as_json(self) -> dict[str, Any]:
        return {
            "utc": self.when.isoformat(timespec="seconds"),
            "ra_h": round(self.ra_h, 6),
            "dec": round(self.dec, 5),
            "radius_arcsec": round(self.radius, 1),
            "bright_pa": round(self.bright_pa, 2),
            "illuminated": round(self.illuminated, 3),
            "alt": round(self.alt, 2),
            "az": round(self.az, 2),
        }


class MoonEphemeris:
    """The Moon's topocentric place, size, bright-limb angle and phase
    (astropy, offline IERS), interpolated on a ``grid`` s grid."""

    def __init__(self, site: tuple[float, float, float] = MINERVA_SITE, grid: float = 60.0):
        self.site, self.grid = site, grid
        self._cache: dict[int, MoonState] = {}

    def exact(self, when: datetime) -> MoonState:
        from astropy.coordinates import AltAz, get_body
        from astropy.time import Time

        from robofast.sky import Site, offline_iers

        offline_iers()
        loc = Site(*self.site).location
        t = Time(when)
        moon = get_body("moon", t, loc)
        sun = get_body("sun", t, loc)
        aa = moon.transform_to(AltAz(obstime=t, location=loc))
        dm = float(moon.distance.to_value("km"))
        ds = float(sun.distance.to_value("km"))
        elong = float(moon.separation(sun).rad)
        phase = math.atan2(ds * math.sin(elong), dm - ds * math.cos(elong))
        return MoonState(
            when,
            float(moon.ra.deg) / 15.0,
            float(moon.dec.deg),
            math.degrees(math.asin(MOON_RADIUS_KM / dm)) * 3600.0,
            float(moon.position_angle(sun).deg) % 360.0,
            (1.0 + math.cos(phase)) / 2.0,
            float(aa.alt.deg),
            float(aa.az.deg),
        )

    def _node(self, k: int) -> MoonState:
        if k not in self._cache:
            self._cache[k] = self.exact(datetime.fromtimestamp(k * self.grid, UTC))
        return self._cache[k]

    def at(self, when: datetime) -> MoonState:
        ts = when.timestamp() / self.grid
        k = math.floor(ts)
        a, b = self._node(k), self._node(k + 1)
        f = ts - k
        dra = ((b.ra_h - a.ra_h + 12.0) % 24.0) - 12.0
        return MoonState(
            when,
            (a.ra_h + f * dra) % 24.0,
            a.dec + f * (b.dec - a.dec),
            a.radius + f * (b.radius - a.radius),
            a.bright_pa,
            a.illuminated,
            a.alt + f * (b.alt - a.alt),
            a.az,
        )


def offset_of(ra_h: float, dec: float, ref: MoonState) -> np.ndarray:
    """(east, north) arcsec of (``ra_h``, ``dec``) from the Moon's centre."""
    dra = (((ra_h - ref.ra_h + 12.0) % 24.0) - 12.0) * 15.0
    return np.array([dra * math.cos(math.radians(ref.dec)) * 3600.0, (dec - ref.dec) * 3600.0])


def place_at(ref: MoonState, o: np.ndarray) -> tuple[float, float]:
    """(ra hours, dec deg) at offset ``o`` (east, north arcsec) from the Moon."""
    dec = ref.dec + float(o[1]) / 3600.0
    cosd = max(1e-6, math.cos(math.radians(ref.dec)))
    return (ref.ra_h + float(o[0]) / 3600.0 / 15.0 / cosd) % 24.0, dec


def unit_pa(pa_deg: float) -> np.ndarray:
    """The (east, north) unit vector at position angle ``pa_deg``."""
    r = math.radians(pa_deg)
    return np.array([math.sin(r), math.cos(r)])


# -- images ------------------------------------------------------------------------------


def _window_sum(a: np.ndarray, r: int) -> np.ndarray:
    """Sum over the (2r+1)^2 window round each pixel (zero outside)."""
    c = np.pad(a, ((r + 1, r), (r + 1, r))).cumsum(0).cumsum(1)
    w = 2 * r + 1
    return c[w:, w:] - c[:-w, w:] - c[w:, :-w] + c[:-w, :-w]


def box_mean(a: np.ndarray, r: int) -> np.ndarray:
    """The (2r+1)^2 box mean (the edges average what is on the frame)."""
    a = np.asarray(a, dtype=float)
    if r <= 0:
        return a.copy()
    return _window_sum(a, r) / _window_sum(np.ones_like(a), r)


def dilate(m: np.ndarray, r: int) -> np.ndarray:
    """``m`` grown by ``r`` pixels (a square)."""
    if r <= 0:
        return m.copy()
    return _window_sum(m.astype(np.int32), r) > 0


def shift(m: np.ndarray, dy: int, dx: int, fill: bool) -> np.ndarray:
    """``m`` moved by (dy, dx) pixels; what comes in is ``fill``."""
    out = np.full_like(m, fill)
    h, w = m.shape
    if abs(dy) >= h or abs(dx) >= w:
        return out
    ys, yd = (slice(0, h - dy), slice(dy, h)) if dy >= 0 else (slice(-dy, h), slice(0, h + dy))
    xs, xd = (slice(0, w - dx), slice(dx, w)) if dx >= 0 else (slice(-dx, w), slice(0, w + dx))
    out[yd, xd] = m[ys, xs]
    return out


def shift_frac(a: np.ndarray, dy: float, dx: float) -> np.ndarray:
    """``a`` moved by (dy, dx) pixels, interpolated linearly; what comes in
    from off the frame repeats the edge."""
    a = np.asarray(a, dtype=float)
    h, w = a.shape
    iy, ix = math.floor(dy), math.floor(dx)
    fy, fx = dy - iy, dx - ix
    out = np.zeros_like(a)
    for ddy, wy in ((0, 1.0 - fy), (1, fy)):
        for ddx, wx in ((0, 1.0 - fx), (1, fx)):
            if wy * wx > 0:
                rows = np.clip(np.arange(h) - iy - ddy, 0, h - 1)
                cols = np.clip(np.arange(w) - ix - ddx, 0, w - 1)
                out += wy * wx * a[rows][:, cols]
    return out


@dataclass
class FauFrame:
    """One FAU snapshot: ``img[row, col]`` is the bin of detector pixels
    from (x0 + col*b, y0 + row*b)."""

    img: np.ndarray
    x0: int
    y0: int
    b: int
    exposure: float
    utc_mid: datetime
    max_adu: float | None = None

    @classmethod
    def from_doc(cls, doc: dict[str, Any], fallback: datetime) -> FauFrame:
        from robofast.frameview import decode_array

        img = doc["image"] if "image" in doc else decode_array(doc)
        roi = doc.get("roi") or {"x": 0, "y": 0}
        exp = float(doc.get("exposure") or 0.0)
        end = doc.get("utc_end")
        t_end = datetime.fromisoformat(end) if end else fallback
        if t_end.tzinfo is None:
            t_end = t_end.replace(tzinfo=UTC)
        return cls(
            np.asarray(img, dtype=float),
            int(roi.get("x", 0)),
            int(roi.get("y", 0)),
            int(doc.get("binning") or 1),
            exp,
            t_end - timedelta(seconds=exp / 2.0),
            doc.get("max_adu"),
        )

    def xy(self) -> tuple[np.ndarray, np.ndarray]:
        """Detector coordinates of the bins' centres (X, Y; grid shaped)."""
        h, w = self.img.shape
        x = self.x0 + (np.arange(w) + 0.5) * self.b - 0.5
        y = self.y0 + (np.arange(h) + 0.5) * self.b - 0.5
        return np.meshgrid(x, y)


@dataclass
class Limb:
    """What one FAU frame shows: ``kind`` ``limb`` (a circle of the Moon's
    radius fits the edge), ``edge`` (an edge, not the limb: e.g. the
    terminator; a line fit), or ``none`` (no edge: all ``lit`` or all dark).
    ``normal`` points from the lit side to the dark side at ``point`` (the
    edge's point nearest the field centre); detector px."""

    kind: str
    lit: np.ndarray
    sky: float
    level: float
    saturated: float
    centre: np.ndarray | None = None
    normal: np.ndarray | None = None
    point: np.ndarray | None = None
    rms: float | None = None
    n_edge: int = 0
    #: A circle of free radius through the edge (diagnostic: the radius
    #: says the plate scale, or that the edge is not the limb).
    free_radius: float | None = None
    free_rms: float | None = None

    def as_json(self) -> dict[str, Any]:
        def r(v: Any) -> Any:
            return None if v is None else [round(float(x), 2) for x in v]

        return {
            "kind": self.kind,
            "lit_fraction": round(float(self.lit.mean()), 4),
            "sky": round(self.sky, 1),
            "level": round(self.level, 1),
            "saturated": round(self.saturated, 4),
            "centre": r(self.centre),
            "normal": r(self.normal),
            "point": r(self.point),
            "rms": None if self.rms is None else round(self.rms, 2),
            "n_edge": self.n_edge,
            "free_radius": None if self.free_radius is None else round(self.free_radius, 1),
            "free_rms": None if self.free_rms is None else round(self.free_rms, 2),
        }


def reconstruct(seed: np.ndarray, mask: np.ndarray, r: int = 4) -> np.ndarray:
    """The parts of ``mask`` connected to ``seed`` (grown ``r`` px a step,
    so gaps narrower than ``r`` are crossed)."""
    cur = seed & mask
    n = int(cur.sum())
    while True:
        nxt = dilate(cur, r) & mask
        m = int(nxt.sum())
        if m == n:
            return nxt
        cur, n = nxt, m


def sky_mask(sm: np.ndarray, sky: float, level: float) -> np.ndarray:
    """The sky: what is under 30 % of the way from the sky to the lit level
    and connected to wide patches of real sky (under 10 %). The Moon's own
    dark ground (maria, craters' shadows) is not connected to the sky
    beyond the limb, so only the outermost lit-to-dark transition is an
    edge (2026-12-16, T4: maria under the half level gave "edges" across the
    disc and fits with an rms of 120-320 px)."""
    span = level - sky
    dark = sm < sky + 0.3 * span
    deep = sm < sky + 0.1 * span
    for r in (7, 2, 0):
        seed = box_mean(deep.astype(float), r) > 0.999 if r else deep
        if seed.any():
            return reconstruct(seed, dark)
    return np.zeros_like(dark)


def analyse(
    fr: FauFrame,
    radius_px: float,
    saturation: float = 60000.0,
    lit_adu: float = 2000.0,
    min_contrast: float = 200.0,
    max_rms: float = 8.0,
    border: int = 4,
) -> Limb:
    """The lit mask of a FAU frame and the limb fitted to its edge.

    The sky and lit levels come from the frame (3x3 smoothed) split halfway
    between them (iterated). The sky is what is dark and connected to the
    sky beyond the limb (:func:`sky_mask`), the Moon all the rest, so the
    edge is the outermost lit-to-dark transition; edge points within
    ``border`` bins of the frame's border are dropped. Saturation only makes
    the lit side flat, so a saturated Moon still gives its edge (moved out
    by the light scattered round it; the exposure is shortened for the next
    frame). The edge points are fitted with a circle of the Moon's radius
    (lit inside) by RANSAC and refined on the inliers; if it does not fit
    it is an ``edge`` (the terminator), placed by a line fit."""
    img = fr.img
    sm = box_mean(img, 1)
    lo, hi = (float(v) for v in np.percentile(sm, [2.0, 98.0]))
    noise = 1.4826 * float(np.median(np.abs(img - sm))) + 1e-9
    if hi - lo < max(min_contrast, 12.0 * noise):
        med = float(np.median(sm))
        all_lit = med > lit_adu
        return Limb(
            "none",
            np.full(img.shape, all_lit),
            sky=med if not all_lit else lo,
            level=med,
            saturated=float(np.mean(img >= 0.95 * saturation)),
        )
    t = 0.5 * (lo + hi)
    lit = sm > t
    sky = level = t
    for _ in range(3):
        if lit.all() or not lit.any():
            break
        level, sky = float(np.median(sm[lit])), float(np.median(sm[~lit]))
        t = 0.5 * (level + sky)
        lit = sm > t
    skyr = sky_mask(sm, sky, level)
    lit = ~skyr
    sat = float(np.mean(img[lit] >= 0.95 * saturation)) if lit.any() else 0.0
    out = Limb("none", lit, sky=sky, level=level, saturated=sat)
    if lit.all() or not lit.any():
        return out
    edge = lit & dilate(skyr, 1)
    m = max(1, border)
    edge[:m, :] = edge[-m:, :] = False
    edge[:, :m] = edge[:, -m:] = False
    iy, ix = np.nonzero(edge)
    if len(ix) < 10:
        return out
    step = max(1, len(ix) // 4000)
    X, Y = fr.xy()
    pts = np.column_stack([X[iy[::step], ix[::step]], Y[iy[::step], ix[::step]]])
    lit_c = np.array([X[lit].mean(), Y[lit].mean()])
    h, w = img.shape
    fc = np.array([fr.x0 + w * fr.b / 2.0 - 0.5, fr.y0 + h * fr.b / 2.0 - 0.5])
    _fit(out, pts, lit_c, fc, radius_px, fr.b, max_rms)
    return out


def _ransac_circle(
    pts: np.ndarray, R: float, lit_c: np.ndarray, tol: float, tries: int = 300
) -> tuple[np.ndarray | None, int]:
    """The centre of the radius-``R`` circle through the most points (within
    ``tol``), the lit side inside: from circles through pairs of points."""
    rng = np.random.default_rng(0)
    best, count = None, -1
    n = len(pts)
    for _ in range(tries):
        i, j = rng.choice(n, 2, replace=False)
        p, q = pts[i], pts[j]
        d = q - p
        L = float(np.hypot(*d))
        if L < 4.0 * tol or L > 2.0 * R:
            continue
        mid = 0.5 * (p + q)
        h = math.sqrt(R * R - 0.25 * L * L)
        u = np.array([-d[1], d[0]]) / L
        for c in (mid + h * u, mid - h * u):
            if float(np.hypot(*(lit_c - c))) > R:
                continue
            k = int((np.abs(np.hypot(*(pts - c).T) - R) < tol).sum())
            if k > count:
                best, count = c, k
    return best, count


def _fit(
    out: Limb,
    pts: np.ndarray,
    lit_c: np.ndarray,
    fc: np.ndarray,
    R: float,
    b: int,
    max_rms: float = 8.0,
):
    m = pts.mean(axis=0)
    # Kasa's algebraic circle, radius free (logged only).
    try:
        q = pts - m
        A = np.column_stack([q[:, 0], q[:, 1], np.ones(len(q))])
        sol, *_ = np.linalg.lstsq(A, -(q[:, 0] ** 2 + q[:, 1] ** 2), rcond=None)
        cx, cy = -sol[0] / 2.0, -sol[1] / 2.0
        r2 = cx * cx + cy * cy - sol[2]
        if r2 > 0:
            fr_ = math.sqrt(r2)
            out.free_radius = fr_
            out.free_rms = float(
                np.sqrt(np.mean((np.hypot(q[:, 0] - cx, q[:, 1] - cy) - fr_) ** 2))
            )
    except np.linalg.LinAlgError:
        pass
    evals, evecs = np.linalg.eigh(np.cov((pts - m).T))
    n = evecs[:, 0]
    if float(np.dot(m - lit_c, n)) < 0:
        n = -n  # lit -> dark
    line_rms = math.sqrt(max(float(evals[0]), 0.0))
    # A circle of radius R, its centre on the lit side: RANSAC, then
    # Gauss-Newton on the inliers (trimmed at 3 rms).
    tol = 2.0 * b + 1.0
    c, _ = _ransac_circle(pts, R, lit_c, tol)
    if c is None:
        c = m - R * n
    res = np.hypot(*(pts - c).T) - R
    keep = np.abs(res) < tol
    rms = float("inf")
    for it in range(40):
        if keep.sum() < 10:
            break
        d = pts - c
        r = np.hypot(d[:, 0], d[:, 1])
        res = r - R
        if it:
            keep = np.abs(res) < max(3.0 * rms, tol)
            if keep.sum() < 10:
                break
        jac = -d[keep] / r[keep, None]
        dc, *_ = np.linalg.lstsq(jac, -res[keep], rcond=None)
        c = c + dc
        rms = float(np.sqrt(np.mean(res[keep] ** 2)))
        if float(np.hypot(*dc)) < 1e-3 and it >= 2:
            break
    out.n_edge = int(keep.sum())
    inliers = float(keep.mean())
    # A limb only if the circle really fits most of the edge (2026-12-16,
    # T4: "limbs" with an rms of 150-330 px gave the mapping centres 2.5x
    # too far apart).
    if inliers >= 0.7 and rms <= max(1.5 * b, 1.2 * line_rms) and rms <= max(max_rms, 1.5 * b):
        v = fc - c
        u = v / max(float(np.hypot(*v)), 1e-9)
        out.kind, out.centre, out.rms = "limb", c, rms
        out.point, out.normal = c + R * u, u
    else:
        t = float(np.dot(fc - m, n))
        out.kind, out.normal, out.rms = "edge", n, line_rms
        out.point = fc - t * n
        out.n_edge = len(pts)


# -- the sky -> FAU mapping ---------------------------------------------------------------


class Mapping:
    """Where the Moon's centre falls on the FAU: ``C = c0 - J o`` for the
    telescope pointed ``o`` (east, north arcsec) from it; ``J`` is the
    plate scale times a rotation and a parity, ``c0`` the field centre plus
    the pointing error. Fitted to the limb circles' centres (recent ones
    weigh more: the field may rotate slowly), with a weak prior that the
    pointing error is small."""

    def __init__(self, scale: float, parity: int, centre: np.ndarray, prior_px: float = 300.0):
        self.s0 = 1.0 / scale  # px per arcsec, the plate scale's
        #: The measured scale over the plate scale's (the mount's moves may
        #: be short: T4 2026-12-15, 0.49-0.75 of the commanded offsets).
        self.k = 1.0
        self.hint = 1 if parity >= 0 else -1
        self.parity = self.hint
        self.theta: float | None = None
        self.c0 = np.asarray(centre, float)
        self.field_centre = np.asarray(centre, float)
        self.prior = prior_px
        self.samples: list[tuple[np.ndarray, np.ndarray]] = []
        #: Corrections of c0 since the last fit (from where limbs fell).
        self.nudges = 0

    @property
    def known(self) -> bool:
        return self.theta is not None

    def J(self, theta: float | None = None, parity: int | None = None) -> np.ndarray:
        th = math.radians(self.theta if theta is None else theta)
        p = self.parity if parity is None else parity
        rot = np.array([[math.cos(th), -math.sin(th)], [math.sin(th), math.cos(th)]])
        return self.s * rot @ np.diag([float(p), 1.0])

    @property
    def s(self) -> float:
        return self.s0 * self.k

    def ratios(self, o: np.ndarray, centre: np.ndarray) -> list[float]:
        """|centre moved| / (plate scale x |offset moved|) against each
        sample (pairs over 60" apart)."""
        out = []
        for so, sc in self.samples:
            do = float(np.hypot(*(np.asarray(o) - so)))
            if do > 60.0:
                out.append(float(np.hypot(*(np.asarray(centre) - sc))) / (self.s0 * do))
        return out

    def add(
        self, o: np.ndarray, centre: np.ndarray, k_range: tuple[float, float] = (0.4, 1.3)
    ) -> dict[str, Any]:
        """Add a limb centre if it agrees with the samples: the centres must
        move as the offsets do, at one scale (``k`` in ``k_range`` of the
        plate scale's, the same for every pair within 35 %); else it is
        rejected. Returns what was decided (logged)."""
        r = self.ratios(o, centre)
        info: dict[str, Any] = {"ratios": [round(v, 3) for v in r]}
        if r:
            ref = self.k if len(self.samples) >= 2 else 1.0
            lo, hi = k_range
            bad = [v for v in r if not lo <= v <= hi]
            if len(self.samples) >= 2:
                bad += [v for v in r if abs(v - ref) > 0.35 * ref]
            if bad:
                info["rejected"] = True
                return info
        self.samples.append((np.asarray(o, float), np.asarray(centre, float)))
        self._scale()
        self.fit()
        info["rejected"] = False
        info["k"] = round(self.k, 3)
        return info

    def nudge(self, v: np.ndarray) -> None:
        """Move ``c0`` by ``v`` (px): a limb fell ``v`` from where the
        mapping put it but gave no sample (its fit failed or was rejected).
        Until the next fit, so the same plan is not made again."""
        self.c0 = self.c0 + np.asarray(v, float)
        self.nudges += 1

    def drop_last(self) -> None:
        """Forget the latest sample (a pointing that missed the Moon)."""
        if self.samples:
            self.samples.pop()
            self._scale()
            if self.samples:
                self.fit()
            else:
                self.theta, self.c0, self.parity = None, self.field_centre.copy(), self.hint

    def _scale(self) -> None:
        r = []
        for i, (o, c) in enumerate(self.samples):
            for o2, c2 in self.samples[i + 1 :]:
                do = float(np.hypot(*(o - o2)))
                if do > 60.0:
                    r.append(float(np.hypot(*(c - c2))) / (self.s0 * do))
        self.k = float(np.median(r)) if r else 1.0

    def _cost(self, thetas: np.ndarray, p: int) -> tuple[np.ndarray, np.ndarray]:
        o = np.array([s[0] for s in self.samples])  # (n, 2)
        C = np.array([s[1] for s in self.samples])
        n = len(self.samples)
        w = 0.85 ** np.arange(n - 1, -1, -1, dtype=float)
        lam = (5.0 / self.prior) ** 2
        th = np.radians(thetas)[:, None]
        cos, sin = np.cos(th), np.sin(th)
        # J o for each theta: s * R(th) @ (p*oe, on)
        ox, oy = p * o[:, 0][None, :], o[:, 1][None, :]
        jx = self.s * (cos * ox - sin * oy)
        jy = self.s * (sin * ox + cos * oy)
        ax, ay = C[:, 0][None, :] + jx, C[:, 1][None, :] + jy  # c0 per sample
        sw = w.sum() + lam
        cx = (ax @ w + lam * self.field_centre[0]) / sw
        cy = (ay @ w + lam * self.field_centre[1]) / sw
        cost = ((ax - cx[:, None]) ** 2 + (ay - cy[:, None]) ** 2) @ w + lam * (
            (cx - self.field_centre[0]) ** 2 + (cy - self.field_centre[1]) ** 2
        )
        return cost, np.column_stack([cx, cy])

    def fit(self) -> None:
        if not self.samples:
            return
        best: dict[int, tuple[float, float, np.ndarray]] = {}
        for p in (self.hint, -self.hint):
            grid = np.arange(0.0, 360.0, 0.5)
            cost, _ = self._cost(grid, p)
            th0 = float(grid[int(np.argmin(cost))])
            fine = th0 + np.arange(-0.6, 0.6, 0.02)
            cost, c0 = self._cost(fine, p)
            k = int(np.argmin(cost))
            best[p] = (float(cost[k]), float(fine[k]) % 360.0, c0[k])
        ch, other = best[self.hint], best[-self.hint]
        # The other parity only when the data say so (one sample fits both).
        p = -self.hint if other[0] < 0.5 * ch[0] - 1.0 else self.hint
        self.parity = p
        _, self.theta, self.c0 = best[p]
        self.nudges = 0

    def as_json(self) -> dict[str, Any]:
        return {
            "theta": None if self.theta is None else round(self.theta, 2),
            "parity": self.parity,
            "k": round(self.k, 3),
            "c0": [round(float(v), 1) for v in self.c0],
            "samples": len(self.samples),
            "nudges": self.nudges,
        }


# -- the constraints -----------------------------------------------------------------------


@dataclass
class Constraint:
    """One step: the Moon's surface brightness a fiber in each FAU bin
    would have seen (ADU/s on the FAU, from the frame at the spectrum's
    middle; NaN where unknown), the light measured, and the frame's lit
    level (ADU/s). ``cls`` and ``frac`` (:func:`classify`) are logged only."""

    index: int
    light: float
    pred: np.ndarray
    level: float = 1.0
    #: The sky (ADU/s), from the frame if it showed the limb (else the
    #: darkest such sky seen: a frame all on the Moon has none, and its
    #: darkest maria pass for sky).
    sky: float = 0.0
    sky_known: bool = True
    cls: str = "?"
    frac: float = float("nan")


def classify(
    lights: list[float],
    lit_frac: float = 0.6,
    dark_frac: float = 0.25,
    min_contrast: float = 1.0e5,
    lit_min: float = 1.5e5,
) -> tuple[list[str], dict[str, float]]:
    """Each step's class from its light: the darkest seen is dark, the
    brightest lit; between, by the fraction of the way (module doc)."""
    if not lights:
        return [], {}
    lo, hi = min(lights), max(lights)
    if hi - lo < min_contrast:
        c = "lit" if lo > lit_min else "dark"
        return [c] * len(lights), {"dark": lo, "lit": hi, "contrast": hi - lo}
    out = []
    for v in lights:
        f = (v - lo) / (hi - lo)
        out.append("lit" if f >= lit_frac else "dark" if f <= dark_frac else "straddle")
    return out, {"dark": lo, "lit": hi, "contrast": hi - lo}


def light_fractions(
    lights: list[float], classes: list[str], levels: dict[str, float], min_contrast: float
) -> list[float]:
    """Each step's light as a fraction of the way from dark to lit."""
    if not lights:
        return []
    if levels.get("contrast", 0.0) < min_contrast:
        return [1.0 if c == "lit" else 0.0 for c in classes]
    lo, hi = levels["dark"], levels["lit"]
    return [min(1.0, max(0.0, (v - lo) / (hi - lo))) for v in lights]


class Feasible:
    """Every FAU bin's misfit, were the fiber there.

    A fiber in a bin would have seen, each step, the Moon's surface
    brightness there (``pred``: the FAU frame at the spectrum's middle,
    sky subtracted, per second, averaged over the fiber; NaN where it
    saturated): the light measured is ``A * pred + B``, the fiber's
    throughput ``A`` and the trace's dark level ``B`` the same for every
    step, unknown, fitted for each bin (weak priors: ``B`` near the darkest
    light, ``A`` near the light's range over the lit level; a fiber on the
    lit Moon gives at least ``lit_min``). The misfit is the sum of the
    squared residuals in units of ``sigma`` of the light's range and
    ``scatter`` of the light itself (the throughput varies), each capped at
    3 sigma (a step misjudged cannot rule the fiber out). The Moon's
    surface brightness is measured, not assumed: a step brighter than any
    before (highlands; 2026-12-16, T1: 1.5x the earlier "lit") rescales
    nothing. The region is the bins within ``delta`` of the best."""

    def __init__(
        self,
        fr: FauFrame,
        sigma: float = 0.15,
        delta: float = 4.0,
        min_contrast: float = 1.0e5,
        scatter: float = 0.2,
        lit_min: float = 1.5e5,
    ) -> None:
        self.shape = fr.img.shape
        self.x0, self.y0, self.b = fr.x0, fr.y0, fr.b
        self.X, self.Y = fr.xy()
        self.sigma, self.delta, self.min_contrast = sigma, delta, min_contrast
        self.scatter = scatter
        self.lit_min = lit_min
        self.constraints: list[Constraint] = []
        self._cache: tuple[tuple, np.ndarray, dict[str, float]] | None = None

    def matches(self, fr: FauFrame) -> bool:
        return (fr.img.shape, fr.x0, fr.y0, fr.b) == (self.shape, self.x0, self.y0, self.b)

    def constraint(
        self,
        index: int,
        light: float,
        fr: FauFrame,
        limb: Limb,
        move_px: np.ndarray,
        fiber_radius: float,
        blur: float = 0.0,
        saturation: float = 60000.0,
    ) -> Constraint:
        """From the frame used, moved by ``move_px`` (detector px) to the
        spectrum's middle; averaged over the fiber (``fiber_radius`` px)
        and any extra ``blur`` px (the drift, when it cannot be predicted)."""
        exp = max(float(fr.exposure), 1e-6)
        if limb.kind == "none":
            surf = np.full(self.shape, (limb.level if limb.lit.all() else limb.sky) / exp)
        else:
            surf = box_mean(fr.img, 1) / exp
            surf[dilate(fr.img >= 0.95 * saturation, 1)] = np.nan
        surf = shift_frac(surf, float(move_px[1]) / self.b, float(move_px[0]) / self.b)
        # A square of the fiber's area (and the blur).
        r = max(0, round((math.sqrt(math.pi) * (fiber_radius + blur) / self.b - 1.0) / 2.0))
        pred = box_mean(surf, r)  # the sky is subtracted in the fit
        return Constraint(
            index,
            light,
            pred.astype(np.float32),
            level=limb.level / exp,
            sky=limb.sky / exp,
            sky_known=limb.kind == "limb",
        )

    def _fit(self) -> tuple[np.ndarray, dict[str, float]]:
        cons = self.constraints
        key = tuple((c.index, c.light) for c in cons)
        if self._cache is not None and self._cache[0] == key:
            return self._cache[1], self._cache[2]
        if not cons:
            s = np.zeros(self.shape)
            self._cache = (key, s, {})
            return s, {}
        L = np.array([c.light for c in cons], dtype=np.float32)[:, None, None]
        known = [c.sky for c in cons if c.sky_known]
        floor = min(known) if known else None
        skies = [c.sky if c.sky_known or floor is None else min(c.sky, floor) for c in cons]
        levels = [max(c.level - k, 1e-6) for c, k in zip(cons, skies, strict=True)]
        P = np.stack([c.pred - np.float32(k) for c, k in zip(cons, skies, strict=True)])
        ok = np.isfinite(P)
        P = np.where(ok, np.maximum(P, 0.0), 0.0).astype(np.float32)
        lo, hi = float(L.min()), float(L.max())
        span = max(hi - lo, self.min_contrast)
        sl = self.sigma * span
        ref = float(np.median(levels))
        a0, sa = span / ref, span / ref  # the light's range over the lit level
        a_min = self.lit_min / ref
        b0, sb = lo, 0.02 * span  # the darkest light: the dark steps pin it
        trim = ok
        var = np.full(P.shape, sl * sl, dtype=np.float32)
        for it in range(5):
            # Weighted least squares for A, B in each bin, with the priors.
            w = np.where(trim, sl * sl / var, 0.0).astype(np.float32)
            ws, wss = (w * P).sum(0), (w * P * P).sum(0)
            wn, wl, wsl = w.sum(0), (w * L).sum(0), (w * P * L).sum(0)
            m11 = wss / sl**2 + 1.0 / sa**2
            m12 = ws / sl**2
            m22 = wn / sl**2 + 1.0 / sb**2
            r1 = wsl / sl**2 + a0 / sa**2
            r2 = wl / sl**2 + b0 / sb**2
            det = m11 * m22 - m12 * m12
            A = (r1 * m22 - r2 * m12) / det
            B = (m11 * r2 - m12 * r1) / det
            # The fiber transmits: a fiber on the lit Moon gives at least
            # --lit-min (so dark steps rule out where the Moon was, before
            # any step is lit).
            low = A < a_min
            A = np.where(low, a_min, A)
            B = np.where(low, (r2 - m12 * a_min) / m22, B)
            # The light's scatter: sigma of the range, plus --light-scatter
            # of the light itself (the throughput varies: 2026-12-16, T1:
            # 2x between two steps at one place on the Moon, 6 min apart).
            var = (sl * sl + (self.scatter * A * P) ** 2).astype(np.float32)
            res = (L - A * P - B) / np.sqrt(var)
            if it >= 1:
                trim = ok & (np.abs(res) < 3.0)
        s = np.where(ok, np.minimum(res * res, 9.0), 0.0).sum(0)
        s = s + ((A - a0) / sa) ** 2 + ((B - b0) / sb) ** 2
        s = s.astype(float)
        k = int(np.argmin(s))
        info = {"A": float(A.flat[k]), "B": float(B.flat[k]), "sigma_light": sl}
        self._cache = (key, s, info)
        return s, info

    def score(self) -> np.ndarray:
        return self._fit()[0]

    def throughput(self) -> dict[str, float]:
        """The best bin's fit: throughput ``A`` (light per ADU/s of the
        Moon's surface on the FAU), dark level ``B``, ``sigma_light``."""
        return self._fit()[1]

    def region(self) -> tuple[np.ndarray, float]:
        s = self.score()
        m = float(s.min())
        return s <= m + self.delta, m

    def estimate(self) -> dict[str, Any]:
        s = self.score()
        m = float(s.min())
        reg = s <= m + self.delta
        w = np.exp(-0.5 * (s[reg] - m))
        x, y = self.X[reg], self.Y[reg]
        mx, my = float(np.average(x, weights=w)), float(np.average(y, weights=w))
        return {
            "x": round(mx, 2),
            "y": round(my, 2),
            "sx": round(math.sqrt(float(np.average((x - mx) ** 2, weights=w))), 2),
            "sy": round(math.sqrt(float(np.average((y - my) ** 2, weights=w))), 2),
            "extent": round(float(max(np.ptp(x), np.ptp(y))), 2),
            "n_px": int(reg.sum()) * self.b * self.b,
            "misfit": round(m, 2),
        }


@dataclass
class Plan:
    psi: float
    offset: np.ndarray
    point: np.ndarray | None = None
    normal: np.ndarray | None = None
    why: str = ""

    def as_json(self) -> dict[str, Any]:
        def r(v: Any) -> Any:
            return None if v is None else [round(float(x), 2) for x in v]

        return {
            "psi": round(self.psi, 2),
            "offset_arcsec": r(self.offset),
            "aim_point": r(self.point),
            "aim_normal": r(self.normal),
            "why": self.why,
        }


def plan_cut(
    moon: MoonState,
    mapping: Mapping,
    feas: Feasible | None,
    angles: tuple[float, ...],
    last_psi: float | None,
    max_offset: float,
    avoid: float | None = None,
) -> Plan:
    """Where to point (offset from the Moon) so the limb halves the region;
    not at PA ``avoid`` (a cut there just failed to shrink it) when another
    of ``angles`` is left."""
    R = moon.radius
    if not mapping.known or feas is None:
        psi = moon.bright_pa
        return Plan(psi, R * unit_pa(psi), why="the bright limb's midpoint on the field centre")
    reg, _ = feas.region()
    pts = np.column_stack([feas.X[reg], feas.Y[reg]])
    if len(pts) > 20000:
        pts = pts[:: len(pts) // 20000]
    c = pts.mean(axis=0)
    J = mapping.J()
    best = None

    def same(p: float, q: float | None) -> bool:
        return q is not None and abs(((p - q + 180) % 360) - 180) < 1e-6

    psis = [(moon.bright_pa + a) % 360.0 for a in angles]
    why = "halve the region"
    if avoid is not None and any(not same(p, avoid) for p in psis):
        psis = [p for p in psis if not same(p, avoid)]
        why += f" (not at PA {avoid:.1f}: the last cut there removed little)"
    for psi in psis:
        v = J @ unit_pa(psi)
        n = v / np.hypot(*v)
        spread = float(np.std((pts - c) @ n))
        if same(psi, last_psi):
            spread *= 0.85  # alternate
        if best is None or spread > best[0]:
            best = (spread, psi, n, float(np.hypot(*v)) * R)
    _, psi, n, r_px = best
    d = pts - c
    proj = d @ n
    perp = d @ np.array([-n[1], n[0]])
    t = float(np.median(proj + perp**2 / (2.0 * r_px)))
    L = c + t * n
    C = L - r_px * n
    o = np.linalg.solve(J, mapping.c0 - C)
    norm = float(np.hypot(*o))
    if norm > max_offset:
        o = o * (max_offset / norm)
    return Plan(psi, o, L, n, why=why)


def limb_offset(fr: FauFrame, limb: Limb, point: np.ndarray, normal: np.ndarray) -> float | None:
    """Where the limb fell along the line through ``point`` along
    ``normal`` (lit -> dark): the distance (detector px, + toward the dark
    side) from ``point`` to the lit-to-sky transition nearest it; None if
    the line crosses none in the frame."""
    h, w = limb.lit.shape
    n = np.asarray(normal, float) / max(float(np.hypot(*normal)), 1e-9)
    reach = float(np.hypot(h, w)) * fr.b * 2.0
    t = np.arange(-reach, reach, 0.5 * fr.b)
    x = point[0] + t * n[0]
    y = point[1] + t * n[1]
    col = np.floor((x - fr.x0 + 0.5) / fr.b).astype(int)
    row = np.floor((y - fr.y0 + 0.5) / fr.b).astype(int)
    on = (col >= 0) & (col < w) & (row >= 0) & (row < h)
    if on.sum() < 2:
        return None
    t, lit = t[on], limb.lit[row[on], col[on]]
    k = np.nonzero(lit[:-1] & ~lit[1:])[0]
    if not len(k):
        return None
    tk = 0.5 * (t[k] + t[k + 1])
    return float(tk[int(np.argmin(np.abs(tk)))])


# -- the telescope ----------------------------------------------------------------------


class ManualMount:
    """Slews through the sequencer's manual-control channel (the operator
    holds the telescope in Manual control: the sequencer checks the lease
    and the open enclosure and applies the pointing model)."""

    def __init__(
        self,
        control_dir: str,
        name: str,
        operator: str,
        reason: str = "fiber_sweep limb",
        timeout: float = 180.0,
        poll: float = 1.0,
    ) -> None:
        self.dir, self.name, self.operator, self.reason = Path(control_dir), name, operator, reason
        self.timeout, self.poll = timeout, poll

    def session(self) -> dict[str, Any]:
        from robofast.console.hold import read_holds

        return ((read_holds(self.dir) or {}).get("manual") or {}).get(self.name) or {}

    async def slew(self, ra_h: float, dec: float) -> dict[str, Any]:
        from robofast.console.hold import read_done, send_command

        cid = send_command(
            self.dir,
            "command",
            [self.name],
            operator=self.operator,
            reason=self.reason,
            manual={"op": "slew", "ra_hours": round(ra_h, 7), "dec_deg": round(dec, 6)},
        )
        t0 = asyncio.get_running_loop().time()
        while asyncio.get_running_loop().time() - t0 < self.timeout:
            for r in self.session().get("results", []):
                if r.get("id") == cid:
                    if not r.get("ok"):
                        raise fs.SweepStopped(f"slew refused: {r}")
                    return r
            done = read_done(self.dir, cid)
            if done and (done.get("result") or {}).get("ok") is False:
                raise fs.SweepStopped(f"slew refused: {done.get('result')}")
            await asyncio.sleep(self.poll)
        raise fs.SweepStopped(f"slew {cid} not done in {self.timeout} s")


# -- the hunt ------------------------------------------------------------------------------


class VirtualClock:
    """The fakes' clock: every wait passes at once."""

    def __init__(self, start: datetime) -> None:
        self.start, self.t = start, 0.0

    def now(self) -> float:
        return self.t

    def utc(self) -> datetime:
        return self.start + timedelta(seconds=self.t)

    async def sleep(self, s: float) -> None:
        self.t += max(float(s), 0.0)
        await asyncio.sleep(0)


class LimbHunt(fs.Sweep):
    def __init__(self, args, guider, spec, weather, mount, ephem) -> None:
        super().__init__(args, guider, spec, weather)
        self.mount, self.ephem = mount, ephem
        self.utc = lambda: datetime.now(UTC)
        self.fau_exp = float(args.fau_exptime)
        self.feas: Feasible | None = None
        self.mapping: Mapping | None = None
        self.lead = float(args.lead)
        #: The first steps' radial search (arcsec) while no limb is seen.
        self.radial = 0.0
        #: Pointings that missed the Moon (planned with the mapping), in a row,
        #: and how many fallback orientations have been used.
        self.misses = 0
        self.fallback = 0
        #: The PA of a cut that removed under --min-shrink of the region.
        self.avoid_psi: float | None = None

    def save_frame(self, i: int, snaps: list[tuple[FauFrame, Limb]]) -> str | None:
        """The FAU frame a step used, for replaying it offline
        (``<log>_fau/stepNN.npz``: the image, its origin, binning, time,
        exposure, and the fit)."""
        if not snaps or not self.args.save_frames:
            return None
        fr, limb = snaps[0]
        d = self.log_path.with_name(self.log_path.stem + "_fau")
        try:
            d.mkdir(parents=True, exist_ok=True)
            path = d / f"step{i:02d}.npz"
            np.savez_compressed(
                path,
                img=fr.img.astype(np.float32),
                origin=np.array([fr.x0, fr.y0, fr.b]),
                exposure=fr.exposure,
                utc_mid=fr.utc_mid.isoformat(),
                limb=json.dumps(limb.as_json()),
            )
            return str(path)
        except OSError as exc:
            self.write({"event": "save_error", "error": repr(exc)})
            return None

    def use_clock(self, clock: VirtualClock) -> None:
        self.sleep, self.now, self.utc = clock.sleep, clock.now, clock.utc

    # -- one snapshot --

    async def snapshot(self) -> FauFrame | None:
        """One FAU frame; the next one's exposure set from it (unsaturated,
        not too faint; a cheap look at every fourth pixel)."""
        a = self.args
        try:
            doc = await self.guider.snapshot(self.fau_exp, max_side=a.fau_max)
        except Exception as exc:
            self.write({"event": "snapshot_error", "error": repr(exc)})
            return None
        fr = FauFrame.from_doc(doc, self.utc())
        sub = fr.img[::4, ::4]
        lo, hi = (float(v) for v in np.percentile(sub, [2.0, 99.0]))
        lit = sub > 0.5 * (lo + hi)
        sat = float(np.mean(sub[lit] >= 0.95 * a.fau_saturation)) if lit.any() else 0.0
        if sat > 0.3:
            self.fau_exp = max(a.fau_min_exptime, self.fau_exp / 4.0)
        elif 200.0 < hi - lo < 0.2 * a.fau_saturation:
            self.fau_exp = min(a.fau_max_exptime, self.fau_exp * 2.0)
        return fr

    async def expose_step(self, i: int, plan: Plan) -> dict[str, Any]:
        """One spectrum, with FAU frames before, during and after it."""
        a, tel = self.args, self.args.telescope
        snaps: list[FauFrame] = []

        async def snap() -> None:
            s = await self.snapshot()
            if s is not None:
                snaps.append(s)

        await snap()
        name = a.object or f"fibhunt-{tel}"
        frame: dict[str, Any] = {
            "kind": "science",
            "exptime": a.exptime,
            "object": name,
            "telescopes": [tel],
            "header": {
                "telescopes": {
                    tel: {
                        "limb_step": i,
                        "limb_psi": round(plan.psi, 2),
                        "moon_east": round(float(plan.offset[0]), 1),
                        "moon_north": round(float(plan.offset[1]), 1),
                    }
                }
            },
        }
        if a.iodine is not None:
            frame["iodine"] = a.iodine
        t_sub = self.utc()
        job = await self.spec.expose(**frame)
        try:
            return await self._finish(job, snaps, snap, t_sub)
        except (asyncio.CancelledError, KeyboardInterrupt):
            # Ctrl-C or SIGTERM: free the spectrograph now, not when the frame
            # ends (2026-12-16: job 12 kept its lease 28 s after a SIGINT).
            await asyncio.shield(self.spec.abort("fiber sweep interrupted"))
            raise

    async def _finish(self, job: dict[str, Any], snaps: list, snap: Any, t_sub: datetime) -> dict:
        a = self.args
        t0 = self.now()
        while True:
            covering = self.utc() < t_sub + timedelta(seconds=a.exptime + a.snap_after)
            if covering:
                await snap()
                view = await self.spec.job(job["id"], wait=0.0)
            else:
                view = await self.spec.job(job["id"], wait=min(5.0, a.exptime))
            if view.get("state") in ("done", "failed", "aborted"):
                break
            if self.now() - t0 > a.exptime + a.job_timeout:
                await self.spec.abort(f"fiber limb: not finished in {a.exptime + a.job_timeout} s")
                raise fs.SweepStopped(f"spectrum job {job['id']} overran")
            await self.sleep(0.0)
        if len(snaps) < 3:
            await snap()  # one after, if the spectrum outran the snapshots
        if view.get("state") != "done":
            raise fs.SweepStopped(
                f"spectrum job {job['id']} {view.get('state')}: {view.get('error')}"
            )
        res = (view.get("results") or [{}])[-1]
        start = res.get("start_utc")
        t_start = datetime.fromisoformat(start) if start else t_sub
        if t_start.tzinfo is None:
            t_start = t_start.replace(tzinfo=UTC)
        return {
            "job": job["id"],
            "result": res,
            "t_mid": t_start + timedelta(seconds=float(a.exptime) / 2.0),
            "snaps": snaps,
        }

    # -- the run --

    async def setup_masks(self, fetch: Any) -> tuple[np.ndarray | None, float]:
        a = self.args
        mask, floor = None, 0.0
        if a.mask_frame:
            mask = fs.trace_mask(await fetch(a.mask_frame))
            floor = a.light_adu
            self.write({"event": "mask", "frame": a.mask_frame, "masked": float(mask.mean())})
        if a.trace_frame:
            if a.trace_offset is not None:
                on = pair_trace(await fetch(a.trace_frame), a.trace_offset)
            else:
                on = fs.trace_mask(await fetch(a.trace_frame))
            mask = ~on if mask is None else (mask | ~on)
            floor = a.light_adu
            self.write(
                {
                    "event": "mask",
                    "trace_frame": a.trace_frame,
                    "trace_offset": a.trace_offset,
                    "on_trace": float(on.mean()),
                    "masked": float(mask.mean()),
                }
            )
            if float(on.mean()) < a.min_trace:
                # Nothing could ever look lit (2026-12-15: a --trace-offset
                # with no partner trace left no bins, and 20 steps all dark).
                raise TraceRefused(
                    f"the trace mask from {a.trace_frame} keeps {on.mean():.2%} of the frame,"
                    f" under {a.min_trace:.2%}: check --trace-frame and --trace-offset"
                )
        return mask, floor

    def first_plan(self, moon: MoonState) -> Plan:
        """The bright limb's midpoint on the field centre, moved out (in) by
        ``self.radial`` arcsec after frames that were all lit (all dark);
        after a pointing that missed the Moon, at the next of ``--angles``
        (nearest the midpoint first)."""
        plan = plan_cut(moon, Mapping(1.0, 1, np.zeros(2)), None, (), None, 1e9)
        if self.fallback:
            order = sorted(self.args.angles, key=lambda v: (abs(v), v))
            psi = (moon.bright_pa + order[self.fallback % len(order)]) % 360.0
            plan = Plan(
                psi, moon.radius * unit_pa(psi), why=f"the limb at PA {psi:.1f} on the field centre"
            )
        if self.radial:
            plan.offset = plan.offset + self.radial * unit_pa(plan.psi)
            plan.why += f', searching {self.radial:+.0f}" radially (no limb seen yet)'
        return plan

    async def run(self) -> int:  # type: ignore[override]
        a = self.args
        moon = self.ephem.at(self.utc())
        calm, rec = await self.wind()
        self.write(
            {"event": "start", "sweep": "limb", "args": fs._args(a), "moon": moon.as_json(), **rec}
        )
        if not calm:
            self.write({"event": "refused", "why": "wind", **rec, "max_wind_mph": a.max_wind})
            return 3
        if moon.alt < a.min_moon_alt:
            why = f"the Moon is at {moon.alt:.1f} deg, under {a.min_moon_alt}"
            self.write({"event": "refused", "why": why})
            return 3
        st = await self.guider.status()
        if st.get("state") in ("guiding", "acquiring", "lost"):
            self.write(
                {"event": "refused", "why": f"the guider is {st.get('state')}: guide_stop first"}
            )
            return 3
        scale = float(a.plate_scale or st.get("plate_scale") or 0.0)
        if scale <= 0:
            raise SystemExit("no plate scale: give --plate-scale (MINERVA FAU 0.265)")
        configured = st.get("fiber_nominal") or st.get("target")
        parity = a.parity
        if parity is None:
            mc = ((st.get("calibrations") or {}).get("mount") or {}) if isinstance(st, dict) else {}
            parity = int(mc.get("parity") or 1)
        fetch = self.fetch or (self.frame_light if a.frame_command else None)
        if fetch is None:
            raise SystemExit("limb needs --frame-command (the light on the trace)")
        try:
            mask, floor = await self.setup_masks(fetch)
        except TraceRefused as exc:
            self.write({"event": "refused", "why": str(exc)})
            return 3
        lights: list[float] = []
        history: list[tuple[int, float]] = []  # the region (px) and misfit, per step
        last_psi: float | None = None
        no_limb = 0
        done = 0
        found = False
        try:
            for i in range(a.max_steps):
                wind = await self.wait_for_calm()
                now = self.utc()
                moon = self.ephem.at(now)
                if moon.alt < a.min_moon_alt:
                    raise fs.SweepStopped(
                        f"the Moon is at {moon.alt:.1f} deg, under {a.min_moon_alt}"
                    )
                radius_px = moon.radius / scale
                mapped = self.mapping is not None and self.mapping.known
                if mapped:
                    plan = plan_cut(
                        moon,
                        self.mapping,
                        self.feas,
                        tuple(a.angles),
                        last_psi,
                        a.max_offset,
                        avoid=self.avoid_psi,
                    )
                else:
                    plan = self.first_plan(moon)
                last_psi = plan.psi
                aim = self.ephem.at(now + timedelta(seconds=self.lead))
                ra, dec = place_at(aim, plan.offset)
                moved = await self.mount.slew(ra, dec)
                await self.sleep(a.limb_settle)
                out = await self.expose_step(i, plan)
                res, frames, t_mid = out["result"], out["snaps"], out["t_mid"]
                # The frame nearest the spectrum's middle says where the limb was.
                snaps = []
                if frames:
                    fr = min(frames, key=lambda f: abs((f.utc_mid - t_mid).total_seconds()))
                    snaps = [
                        (
                            fr,
                            analyse(
                                fr, radius_px, a.fau_saturation, a.fau_lit_adu, max_rms=a.limb_rms
                            ),
                        )
                    ]
                fau_file = self.save_frame(i, snaps)
                self.lead = max(5.0, (t_mid - now).total_seconds())
                light = fs.excess(await fetch(res.get("file")), mask=mask, floor=floor)
                lights.append(light)
                # The mapping, from every limb seen.
                if self.mapping is None and snaps:
                    fr0 = snaps[0][0]
                    h, w = fr0.img.shape
                    centre = np.array(
                        [fr0.x0 + w * fr0.b / 2.0 - 0.5, fr0.y0 + h * fr0.b / 2.0 - 0.5]
                    )
                    self.mapping = Mapping(scale, parity, centre)
                sample = None
                for fr, limb in snaps:
                    if limb.kind == "limb" and limb.centre is not None and self.mapping is not None:
                        o_eff = offset_of(ra, dec, self.ephem.at(fr.utc_mid))
                        sample = self.mapping.add(o_eff, limb.centre)
                # A planned cut that found no Moon at all is a failed pointing,
                # not a dark step (2026-12-16, T4: a bad mapping sent the field
                # off the Moon and the same plan was repeated): forget the
                # mapping's latest sample, fall back to the limb on the field
                # centre at another orientation; stop after --max-misses.
                miss = bool(snaps and snaps[0][1].kind == "none")
                if miss:
                    # Counted whatever the mapping's state (2026-12-16: a known
                    # but wrong mapping repeated a step with no Moon 8 times).
                    self.misses += 1
                    if mapped:
                        self.fallback += 1
                    if self.mapping is not None and self.mapping.known:
                        self.mapping.drop_last()
                    self.write(
                        {
                            "event": "pointing_miss",
                            "index": i,
                            "misses": self.misses,
                            "lit_fraction": float(snaps[0][1].lit.mean()),
                            "mapping": None if self.mapping is None else self.mapping.as_json(),
                        }
                    )
                elif snaps:
                    self.misses = 0
                # Where the limb fell, when it gave the mapping no sample (no
                # fit, or one out of line): move c0 by what it missed along
                # the cut's normal, so the next plan is not the same one
                # (2026-12-16, T4: one plan repeated 7 times, the limb 50 px
                # from where it was aimed every time).
                nudge = None
                if (
                    mapped
                    and plan.normal is not None
                    and snaps
                    and not miss
                    and self.mapping is not None
                    and self.mapping.known
                    and (sample is None or sample.get("rejected"))
                ):
                    fr, limb = snaps[0]
                    m_snap = self.ephem.at(fr.utc_mid)
                    o_eff = offset_of(ra, dec, m_snap)
                    J = self.mapping.J()
                    r_px = float(np.hypot(*(J @ unit_pa(plan.psi)))) * m_snap.radius
                    pred = self.mapping.c0 - J @ o_eff + r_px * plan.normal
                    d = limb_offset(fr, limb, pred, plan.normal)
                    if d is not None and abs(d) > fr.b:
                        self.mapping.nudge(d * plan.normal)
                        nudge = round(d, 1)
                # The constraint, from that frame moved to the spectrum's middle.
                cons = None
                region_before = (
                    int(self.feas.region()[0].sum())
                    if self.feas is not None and self.feas.constraints
                    else None
                )
                if snaps and not miss:
                    fr, limb = snaps[0]
                    if self.feas is None:
                        self.feas = Feasible(
                            fr,
                            a.light_sigma,
                            min_contrast=a.min_contrast,
                            scatter=a.light_scatter,
                            lit_min=a.lit_min,
                        )
                    if self.feas.matches(fr):
                        o_snap = offset_of(ra, dec, self.ephem.at(fr.utc_mid))
                        o_mid = offset_of(ra, dec, self.ephem.at(t_mid))
                        extra = 0.0
                        if self.mapping is not None and self.mapping.known:
                            move = -self.mapping.J() @ (o_mid - o_snap)
                        else:
                            move = np.zeros(2)
                            extra = float(np.hypot(*(o_mid - o_snap))) / scale
                        cons = self.feas.constraint(
                            i, light, fr, limb, move, a.fiber_radius, extra, a.fau_saturation
                        )
                        self.feas.constraints.append(cons)
                no_limb = 0 if any(lm.kind == "limb" for _, lm in snaps) else no_limb + 1
                if no_limb and snaps and not mapped:
                    # No edge: all lit, point farther out; all dark, farther in
                    # (2/3 of the field's short side each time).
                    fr0, lm0 = snaps[0]
                    step = 0.67 * min(fr0.img.shape) * fr0.b * scale
                    self.radial += step if lm0.lit.mean() > 0.5 else -step
                classes, levels = classify(
                    lights, a.lit_frac, a.dark_frac, a.min_contrast, a.lit_min
                )
                fracs = light_fractions(lights, classes, levels, a.min_contrast)
                if self.feas is not None:
                    for c in self.feas.constraints:
                        c.cls = classes[c.index]
                        c.frac = fracs[c.index]
                est = self.feas.estimate() if self.feas is not None else None
                if est is not None and configured:
                    est["dx"] = round(est["x"] - float(configured[0]), 2)
                    est["dy"] = round(est["y"] - float(configured[1]), 2)
                # A cut that removed little of the region: another PA next.
                shrink = None
                if region_before and cons is not None and self.feas is not None:
                    shrink = 1.0 - float(self.feas.region()[0].sum()) / region_before
                self.avoid_psi = (
                    plan.psi if mapped and shrink is not None and shrink < a.min_shrink else None
                )
                self.write(
                    {
                        "event": "limb_step",
                        "index": i,
                        **plan.as_json(),
                        "slew": {"ra_h": round(ra, 7), "dec": round(dec, 6)},
                        "slew_result": moved,
                        "moon": moon.as_json(),
                        "lead_s": round(self.lead, 1),
                        **wind,
                        "frame": res.get("file"),
                        "exptime": res.get("exptime"),
                        "test": res.get("test"),
                        "job": out["job"],
                        "t_mid": t_mid.isoformat(timespec="milliseconds"),
                        "snapshots": [
                            {
                                "utc_mid": f.utc_mid.isoformat(timespec="milliseconds"),
                                "exposure": f.exposure,
                                "max_adu": f.max_adu,
                            }
                            for f in frames
                        ],
                        "fau": [
                            {
                                "utc_mid": f.utc_mid.isoformat(timespec="milliseconds"),
                                "exposure": f.exposure,
                                **lm.as_json(),
                            }
                            for f, lm in snaps
                        ],
                        "fau_exptime_next": self.fau_exp,
                        "light": light,
                        "class": classes[-1],
                        "constrained": cons is not None,
                        "mapping": None if self.mapping is None else self.mapping.as_json(),
                        "mapping_sample": sample,
                        "nudge_px": nudge,
                        "region_px": None if est is None else est["n_px"],
                        "shrink": None if shrink is None else round(shrink, 3),
                        "pointing_miss": miss,
                        "fau_file": fau_file,
                    }
                )
                self.write(
                    {
                        "event": "limb_estimate",
                        "index": i,
                        "classes": classes,
                        "levels": levels,
                        "estimate": est,
                        "fit": None if self.feas is None else self.feas.throughput(),
                    }
                )
                done += 1
                if self.misses >= a.max_misses:
                    raise fs.SweepStopped(
                        f"{self.misses} steps in a row found no Moon edge in the FAU field (all"
                        " sky or all Moon): the pointing, the sky->FAU mapping or the mount's"
                        " moves are not to be trusted"
                    )
                if no_limb >= 5 and (self.mapping is None or not self.mapping.known):
                    raise fs.SweepStopped("no limb in the FAU field in 5 steps: check the pointing")
                if (
                    len(lights) >= a.max_dark_steps
                    and levels.get("contrast", 0.0) < a.min_contrast
                    and set(classes) == {"dark"}
                ):
                    # The limb was seen but the trace never lit: the fiber is
                    # not in the field, or the light is not measured (the
                    # trace mask, --light-adu, --exptime).
                    raise fs.SweepStopped(
                        f"no light on the trace in {len(lights)} steps (contrast"
                        f" {levels.get('contrast', 0.0):.3g} under {a.min_contrast:.3g}): the fiber"
                        " is outside the FAU field, or check --trace-frame, --light-adu, --exptime"
                    )
                if est is not None:
                    history.append((est["n_px"], est["misfit"]))
                if (
                    est is not None
                    and done >= a.min_steps
                    and levels.get("contrast", 0.0) >= a.min_contrast
                ):
                    why = None
                    if 2.0 * max(est["sx"], est["sy"]) <= a.stop_px:
                        why = f"2 sigma under {a.stop_px} px"
                    elif classes[-1] == "straddle" and est["n_px"] <= a.found_straddle_px:
                        why = f"a straddle left {est['n_px']} px"
                    elif (
                        len(history) >= 2
                        and all(n <= a.found_px for n, _ in history[-2:])
                        and abs(history[-1][1] - history[-2][1]) <= 1.0
                    ):
                        # Little left to gain (2026-12-16: T1 and T2 were
                        # found, then lost to the old fixed lit level).
                        why = f"the region under {a.found_px:.0f} px with the misfit flat"
                    if why:
                        self.write({"event": "found_rule", "index": i, "why": why})
                        found = True
                        break
        except fs.SweepStopped as exc:
            self.write({"event": "stopped", "why": str(exc), "done": done})
            return 2
        est = self.feas.estimate() if self.feas is not None else None
        if est is not None and configured:
            est["dx"] = round(est["x"] - float(configured[0]), 2)
            est["dy"] = round(est["y"] - float(configured[1]), 2)
        self.write(
            {
                "event": "found" if found else "estimate",
                "steps": done,
                "configured": configured,
                **(est or {}),
            }
        )
        self.write({"event": "end", "done": done})
        return 0 if found else 4


# -- the fakes ----------------------------------------------------------------------------


class LinearMoon:
    """An ephemeris for the fakes: the Moon moving uniformly on the sky."""

    def __init__(
        self,
        t0: datetime,
        ra_h: float = 1.5,
        dec: float = 8.0,
        rate: tuple[float, float] = (0.45, 0.25),
        radius: float = 900.0,
        bright_pa: float = 250.0,
        illuminated: float = 0.38,
        alt: float = 50.0,
    ) -> None:
        self.t0, self.ra_h, self.dec, self.rate = t0, ra_h, dec, rate
        self.radius, self.bright_pa, self.illuminated, self.alt = (
            radius,
            bright_pa,
            illuminated,
            alt,
        )

    @classmethod
    def like(cls, m: MoonState, rate: tuple[float, float] = (0.45, 0.25)) -> LinearMoon:
        return cls(m.when, m.ra_h, m.dec, rate, m.radius, m.bright_pa, m.illuminated, m.alt)

    def at(self, when: datetime) -> MoonState:
        dt = (when - self.t0).total_seconds()
        dec = self.dec + self.rate[1] * dt / 3600.0
        ra = self.ra_h + self.rate[0] * dt / 3600.0 / 15.0 / math.cos(math.radians(self.dec))
        return MoonState(
            when, ra % 24.0, dec, self.radius, self.bright_pa, self.illuminated, self.alt, 180.0
        )


class FakeMoonSky:
    """The FAU's view of the Moon: a lit crescent (limb and terminator,
    seeing-blurred, saturating) where the mount points, the Moon drifting
    off it at its own rate, a pointing error and a random jitter per slew;
    and the hidden fiber's light."""

    def __init__(
        self,
        clock: VirtualClock,
        ephem: Any,
        *,
        sensor: tuple[int, int] = (1936, 1216),
        scale: float = 0.265,
        theta: float = 103.0,
        parity: int = -1,
        pointing_error: tuple[float, float] = (60.0, -40.0),
        jitter: float = 8.0,
        fiber: tuple[float, float] = (951.0, 621.0),
        fiber_radius: float = 3.0,
        seeing: float = 4.0,
        sky: float = 300.0,
        rate: float = 2.0e5,
        noise: float = 8.0,
        saturation: float = 65535.0,
        seed: int = 1,
        maria: float = 0.0,
    ) -> None:
        self.clock, self.ephem, self.sensor, self.scale = clock, ephem, sensor, scale
        #: How much darker the Moon's dark ground (maria) is than the
        #: highlands, as a fraction of the lit level (0: a uniform Moon).
        self.maria = maria
        th = math.radians(theta)
        rot = np.array([[math.cos(th), -math.sin(th)], [math.sin(th), math.cos(th)]])
        self.J = rot @ np.diag([float(parity), 1.0]) / scale
        self.Jinv = np.linalg.inv(self.J)
        self.c_field = np.array([sensor[0] / 2.0 - 0.5, sensor[1] / 2.0 - 0.5])
        self.perr = np.array(pointing_error, float)
        self.jitter, self.fiber, self.fiber_radius = jitter, np.array(fiber, float), fiber_radius
        self.seeing, self.sky, self.rate, self.noise, self.sat = (
            seeing,
            sky,
            rate,
            noise,
            saturation,
        )
        self.rng = np.random.default_rng(seed)
        self.pointing: tuple[float, float] | None = None
        self.jit = np.zeros(2)

    def centre(self, when: datetime) -> np.ndarray:
        m = self.ephem.at(when)
        if self.pointing is None:
            return np.array([1e9, 1e9])
        o = offset_of(self.pointing[0], self.pointing[1], m)
        return self.c_field + self.perr + self.jit - self.J @ o

    def lit(self, X: np.ndarray, Y: np.ndarray, when: datetime) -> np.ndarray:
        """0..1: how lit each detector point is (a ramp over the seeing)."""
        m = self.ephem.at(when)
        C = self.centre(when)
        R = m.radius / self.scale
        dx, dy = X - C[0], Y - C[1]
        limb = R - np.hypot(dx, dy)
        sx = self.Jinv[0, 0] * dx + self.Jinv[0, 1] * dy  # arcsec east
        sy = self.Jinv[1, 0] * dx + self.Jinv[1, 1] * dy  # arcsec north
        u = unit_pa(m.bright_pa)
        along = sx * u[0] + sy * u[1]
        across = -sx * u[1] + sy * u[0]
        xt = (1.0 - 2.0 * m.illuminated) * np.sqrt(np.maximum(m.radius**2 - across**2, 0.0))
        term = (along - xt) / self.scale
        return np.clip(0.5 + np.minimum(limb, term) / self.seeing, 0.0, 1.0)

    def albedo(self, X: np.ndarray, Y: np.ndarray, when: datetime) -> np.ndarray | float:
        """The ground's brightness, fixed on the Moon: patches of maria
        ``maria`` darker, under the half level for ``maria`` > 0.5 (T4's
        frames, 2026-12-16)."""
        if not self.maria:
            return 1.0
        d = np.stack([X, Y], axis=-1) - self.centre(when)
        sx = d @ self.Jinv[0]  # arcsec east of the centre
        sy = d @ self.Jinv[1]
        wave = np.sin(sx / 37.0 + 0.4) * np.sin(sy / 29.0) + 0.5 * np.sin((sx + sy) / 53.0)
        return 1.0 - self.maria * np.clip(2.0 * wave - 0.6, 0.0, 1.0)

    def image(self, exposure: float, b: int, when: datetime) -> np.ndarray:
        w, h = self.sensor[0] // b, self.sensor[1] // b
        x = (np.arange(w) + 0.5) * b - 0.5
        y = (np.arange(h) + 0.5) * b - 0.5
        X, Y = np.meshgrid(x, y)
        img = self.sky + self.rate * exposure * self.lit(X, Y, when) * self.albedo(X, Y, when)
        img = img + self.rng.normal(0.0, self.noise, img.shape)
        return np.clip(img, 0.0, self.sat)

    def fiber_light(self, start: datetime, exptime: float) -> float:
        """The fraction of the fiber lit (times the ground's brightness),
        over the exposure."""
        r = self.fiber_radius
        ang = np.linspace(0, 2 * math.pi, 8, endpoint=False)
        px = np.concatenate([[0.0], 0.5 * r * np.cos(ang), r * np.cos(ang)]) + self.fiber[0]
        py = np.concatenate([[0.0], 0.5 * r * np.sin(ang), r * np.sin(ang)]) + self.fiber[1]
        f = [
            float(np.mean(self.lit(px, py, t) * self.albedo(px, py, t)))
            for t in (start + timedelta(seconds=exptime * (k + 0.5) / 5) for k in range(5))
        ]
        return float(np.mean(f))


class FakeMount:
    def __init__(self, sky: FakeMoonSky, slew_time: float = 4.0) -> None:
        self.sky, self.slew_time = sky, slew_time
        self.calls: list[tuple[float, float]] = []

    async def slew(self, ra_h: float, dec: float) -> dict[str, Any]:
        self.calls.append((ra_h, dec))
        await self.sky.clock.sleep(self.slew_time)
        self.sky.pointing = (ra_h, dec)
        self.sky.jit = self.sky.rng.normal(0.0, self.sky.jitter, 2)
        return {"ok": True, "ra_hours": round(ra_h, 6), "dec_deg": round(dec, 5)}


class FakeLimbGuider:
    """A guider that is not guiding and answers ``/snapshot``."""

    def __init__(self, sky: FakeMoonSky, readout: float = 0.8, state: str = "idle") -> None:
        self.sky, self.readout, self.state = sky, readout, state
        self.fiber = [879.0, 675.0]
        self.snapshots: list[float] = []

    async def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "plate_scale": self.sky.scale,
            "fiber_nominal": self.fiber,
            "target": self.fiber,
        }

    async def snapshot(
        self, exposure: float, *, max_side: int = 1024, timeout: float = 60.0
    ) -> dict[str, Any]:
        if self.state in ("guiding", "acquiring", "lost"):
            raise RuntimeError("guider: 409 guiding: stop the guide loop before a snapshot")
        self.snapshots.append(exposure)
        clock = self.sky.clock
        b = max(1, math.ceil(max(self.sky.sensor) / max_side))
        await clock.sleep(exposure)
        end = clock.utc()
        img = self.sky.image(exposure, b, end - timedelta(seconds=exposure / 2))
        await clock.sleep(self.readout)
        return {
            "image": img,
            "binning": b,
            "roi": {"x": 0, "y": 0, "width": self.sky.sensor[0], "height": self.sky.sensor[1]},
            "exposure": exposure,
            "utc_end": end.isoformat(),
            "max_adu": float(img.max()),
        }


class FakeMoonKiwiSpec(fs.FakeKiwiSpec):
    """KiwiSpec seeing the hidden fiber's share of the Moon (with the
    surface's brightness varying by ``surface`` from place to place)."""

    def __init__(
        self,
        sky: FakeMoonSky,
        lit_counts: float = 1.0e5,
        readout: float = 20.0,
        surface: float = 0.15,
    ) -> None:
        super().__init__(expmeter=False)
        self.sky, self.lit_counts, self.readout, self.surface = sky, lit_counts, readout, surface
        self.starts: list[datetime] = []

    async def expose(self, **frame: Any) -> dict[str, Any]:
        self.frames.append(frame)
        start = self.sky.clock.utc()
        self.starts.append(start)
        f = self.sky.fiber_light(start, float(frame["exptime"]))
        var = 1.0 + self.surface * math.sin(0.7 * len(self.frames))
        self.counts.append(120.0 + self.lit_counts * f * var)
        return {"id": len(self.frames), "state": "queued"}

    async def job(self, job_id: int, wait: float = 0.0) -> dict[str, Any]:
        f = self.frames[job_id - 1]
        end = self.starts[job_id - 1] + timedelta(seconds=float(f["exptime"]) + self.readout)
        clock = self.sky.clock
        left = (end - clock.utc()).total_seconds()
        if left > 0 and wait > 0:
            await clock.sleep(min(wait, left))
            left = (end - clock.utc()).total_seconds()
        if left > 0:
            return {"id": job_id, "state": "running", "results": []}
        name = f"n20261216.{f['object']}.test.{job_id:04d}.fits"
        res = {
            "file": name,
            "exptime": f["exptime"],
            "test": True,
            "start_utc": self.starts[job_id - 1].isoformat(),
        }
        return {"id": job_id, "state": "done", "results": [res]}


# -- the command line ------------------------------------------------------------------


def add_arguments(p: argparse.ArgumentParser) -> None:
    """``limb``'s own options (fiber_sweep's parser)."""
    g = p.add_argument_group("limb (the Moon-limb fiber finder)")
    g.add_argument("--control-dir", help="limb: the enclosure's sequencer control directory")
    g.add_argument(
        "--mount-name", help="limb: the telescope as the sequencer names it (default: lower case)"
    )
    g.add_argument(
        "--trace-offset",
        type=float,
        help="limb: the --trace-frame is lit through this fiber and one other, whose "
        "traces lie this many raw rows away (theirs minus this one's: T1 -15, T2 +15)",
    )
    g.add_argument(
        "--min-trace",
        type=float,
        default=0.01,
        help="limb: refuse if the trace mask keeps under this fraction of the frame (0.01)",
    )
    g.add_argument(
        "--max-misses",
        type=int,
        default=4,
        help="limb: stop after this many steps in a row with no Moon edge in the field (4)",
    )
    g.add_argument(
        "--found-px",
        type=float,
        default=100.0,
        help="limb: found when the region is under this (px) for 2 steps, the misfit flat (100)",
    )
    g.add_argument(
        "--found-straddle-px",
        type=float,
        default=40.0,
        help="limb: found when a straddle leaves the region under this (px) (40)",
    )
    g.add_argument(
        "--min-shrink",
        type=float,
        default=0.2,
        help="limb: a cut that removes less than this fraction of the region is"
        " not repeated at the same PA (0.2)",
    )
    g.add_argument(
        "--limb-rms",
        type=float,
        default=8.0,
        help="limb: px; a limb circle fitting worse is not used for the mapping (8)",
    )
    g.add_argument(
        "--no-save-frames",
        dest="save_frames",
        action="store_false",
        help="limb: do not save each step's FAU frame (<log>_fau/stepNN.npz)",
    )
    g.add_argument(
        "--max-dark-steps",
        type=int,
        default=8,
        help="limb: stop after this many steps with no light on the trace (8)",
    )
    g.add_argument("--operator", default="fiber_sweep", help="limb: who sends the slews")
    g.add_argument(
        "--object", help="limb: the spectra's OBJECT (and file name; default fibhunt-<telescope>)"
    )
    g.add_argument("--max-steps", type=int, default=20, help="limb: spectra at most (20)")
    g.add_argument("--min-steps", type=int, default=6, help="limb: spectra at least (6)")
    g.add_argument(
        "--stop-px",
        type=float,
        default=3.0,
        help="limb: stop when the estimate's 2 sigma is under (3)",
    )
    g.add_argument("--min-moon-alt", type=float, default=20.0, help="limb: deg (20)")
    g.add_argument(
        "--max-offset", type=float, default=2400.0, help="limb: arcsec from the Moon at most"
    )
    g.add_argument(
        "--angles",
        type=fs._floats,
        default=list(ANGLES),
        help="limb: limb orientations, deg from the bright limb's midpoint",
    )
    g.add_argument("--limb-settle", type=float, default=2.0, help="limb: s after each slew (2)")
    g.add_argument("--lead", type=float, default=25.0, help="limb: first slew's lead, s (25)")
    g.add_argument("--snap-after", type=float, default=1.0, help="limb: FAU frames until s after")
    g.add_argument("--fau-exptime", type=float, default=0.05, help="limb: first FAU exposure s")
    g.add_argument("--fau-min-exptime", type=float, default=0.001)
    g.add_argument("--fau-max-exptime", type=float, default=1.0)
    g.add_argument("--fau-max", type=int, default=1024, help="limb: FAU frame side at most (px)")
    g.add_argument("--fau-saturation", type=float, default=60000.0)
    g.add_argument(
        "--fau-lit-adu", type=float, default=2000.0, help="limb: a flat FAU frame over this is lit"
    )
    g.add_argument("--parity", type=int, help="limb: FAU parity (+1/-1; default the guider's)")
    g.add_argument("--fiber-radius", type=float, default=3.0, help="limb: FAU px (3)")
    g.add_argument(
        "--light-sigma",
        type=float,
        default=0.15,
        help="limb: the light's scatter, as a fraction of its range (0.15)",
    )
    g.add_argument(
        "--light-scatter",
        type=float,
        default=0.2,
        help="limb: the light's scatter, as a fraction of itself (the throughput varies: 0.2)",
    )
    g.add_argument("--lit-frac", type=float, default=0.6)
    g.add_argument("--dark-frac", type=float, default=0.25)
    g.add_argument("--min-contrast", type=float, default=1.0e5, help="limb: lit-dark ADU (1e5)")
    g.add_argument("--lit-min", type=float, default=1.5e5, help="limb: ADU (1.5e5)")
    g.add_argument(
        "--site",
        type=fs._floats,
        default=list(MINERVA_SITE),
        help="limb: lat,lon east,elev m (MINERVA)",
    )
    g.add_argument("--at", help="limb --dry-run: the UTC time to plan for (default now)")
    g.add_argument(
        "--dry-fiber",
        type=fs._floats,
        default=[72.0, -54.0],
        help="limb --dry-run: the hidden fiber's offset from the configured pixel",
    )


async def amain(a: argparse.Namespace, fakes: tuple[Any, ...] | None = None) -> int:
    if a.exptime is None:
        a.exptime = 2.0
    if not 0 < a.exptime <= 10.0:
        raise SystemExit("limb: --exptime must be short (0-10 s; 1-3 s)")
    site = tuple(a.site)
    if fakes is not None:
        guider, spec, weather, mount, ephem, clock = fakes
        hunt = LimbHunt(a, guider, spec, weather, mount, ephem)
        hunt.use_clock(clock)
        if a.frame_command:
            hunt.fetch = fake_fetch(a, spec)
        return await hunt.run()
    if a.dry_run:
        return await dry_run(a, site)
    if not (a.guider and a.kiwispec and a.weather and a.control_dir):
        raise SystemExit("--guider, --kiwispec, --weather and --control-dir are required")
    from robofast.devices.kiwispec_service import KiwiSpecRemote
    from robofast.guider.service import GuiderRemote

    guider = GuiderRemote(a.guider, scope=a.telescope, timeout=30.0)
    spec = KiwiSpecRemote(a.kiwispec, client=f"fiber_sweep/{a.telescope}", queue_wait=a.queue_wait)
    mount = ManualMount(a.control_dir, a.mount_name or a.telescope.lower(), a.operator)
    if not mount.session().get("active"):
        raise SystemExit(
            f"{mount.name} is not in an active manual session in {a.control_dir}: take it first"
        )
    hunt = LimbHunt(a, guider, spec, fs.Weather(a.weather), mount, MoonEphemeris(site))
    return await hunt.run()


class TraceRefused(Exception):
    pass


def pair_trace(img: np.ndarray, offset_px: float, block: int = fs.BIN) -> np.ndarray:
    """The traces of one fiber in a binned frame lit through two (no frame
    of it alone: T1 and T2, n20261212.HD177329.0003): its trace bins are
    those with the other fiber's trace ``offset_px`` raw rows away (the
    other's row minus this one's, e.g. T1 at 968, T2 at 953: -15 for T1,
    +15 for T2), within a bin; then grown by a bin, as
    :func:`~robofast.sites.minerva.fiber_sweep.trace_mask`."""
    on = fs.trace_mask(img, grow=0)
    d = round(offset_px / block)
    if d == 0:
        raise ValueError("trace offset under a bin: the traces cannot be told apart")
    partner = np.zeros_like(on)
    for k in (d - 1, d, d + 1):
        if k:
            partner |= shift(on, -k, 0, False)  # partner[r] = on[r + k]
    keep = on & partner & ~shift(on, d, 0, False)  # not itself the other's
    return dilate(keep, 1)


def fake_fetch(a: argparse.Namespace, spec: Any) -> Any:
    """The fake spectrograph's frames, the real ``--trace-frame`` and
    ``--mask-frame`` names standing for its own (they are not its jobs:
    2026-12-15, a dry run with a real trace frame's name crashed). With
    ``--trace-offset`` the trace frame is lit through a second fiber too,
    that far away, as the real one is."""
    names = {a.trace_frame: "trace", a.mask_frame: "mask"}

    async def fetch(file: str) -> np.ndarray:
        img = await spec.fake_frame(names.get(file, file) if file else file)
        if file == a.trace_frame and getattr(a, "trace_offset", None) is not None:
            d = round(a.trace_offset / fs.BIN)
            img = img.copy()
            img[10 + d : 118 + d : 12, 8:120] += 3000.0  # the other fiber's traces
        return img

    return fetch


async def dry_run(a: argparse.Namespace, site: tuple[float, ...]) -> int:
    """Print the first placement for the real Moon (now or ``--at``), then
    rehearse the whole hunt against fakes with that Moon."""
    when = datetime.fromisoformat(a.at) if a.at else datetime.now(UTC)
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    moon = MoonEphemeris(site).exact(when)  # type: ignore[arg-type]
    print(f"Moon at {when.isoformat(timespec='seconds')}: {moon.as_json()}")
    if moon.alt < a.min_moon_alt:
        print(f"refused: the Moon is at {moon.alt:.1f} deg, under {a.min_moon_alt}")
        return 3
    scale = a.plate_scale or 0.265
    plan = plan_cut(moon, Mapping(scale, 1, np.zeros(2)), None, (), None, a.max_offset)
    ra, dec = place_at(moon, plan.offset)
    print(
        f'first placement: limb PA {plan.psi:.1f} deg, offset east {plan.offset[0]:.1f}"'
        f' north {plan.offset[1]:.1f}" -> slew ra {ra:.6f} h, dec {dec:.5f} deg '
        f'(Moon radius {moon.radius:.0f}" = {moon.radius / scale:.0f} FAU px)'
    )
    clock = VirtualClock(when)
    ephem = LinearMoon.like(moon)
    fib = (879.0 + a.dry_fiber[0], 675.0 + a.dry_fiber[1])
    sky = FakeMoonSky(clock, ephem, scale=scale, fiber=fib)
    hunt = LimbHunt(
        a, FakeLimbGuider(sky), FakeMoonKiwiSpec(sky), fs.FakeWeather(a.dry_wind),
        FakeMount(sky), ephem,
    )  # fmt: skip
    hunt.use_clock(clock)
    a.frame_command = a.frame_command or "dry-run"
    hunt.fetch = fake_fetch(a, hunt.spec)
    code = await hunt.run()
    print(f"rehearsal (fakes, hidden fiber at {fib}): exit {code}; log {a.log}")
    return code
