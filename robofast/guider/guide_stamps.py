"""Guide stamps: a fiber-centred cut-out of every guide frame, one FITS file each.

With ``guide_stamps`` in the guider service's config, the guide loop keeps
the pixels of every guide frame, valid or not, around the fiber
(:class:`StampRecord`), and :class:`GuideStamps` writes each to its own
FITS file every ``interval`` seconds::

    "guide_stamps": {"dir": "/data/minerva/t1", "size": 64, "interval": 5.0,
                     "site": {"timezone": "America/Phoenix"}}

    <dir>/<night>/<night>.<scope>.guide.<NNNNNN>.fits
    e.g. /data/minerva/t1/n20261213/n20261213.t1.guide.000001.fits

The files sit in the night's directory next to the telescope's other frames,
as legacy MINERVA did, numbered from 1 each night (a restart continues after
the highest number already there).

Why (MINERVA 2026-12-13): RVs at the m/s level need the light that went into
the fiber, frame by frame: an exposure meter rebuilt from an aperture at the
fiber's position, the flux-weighted midpoint, and studies of contamination
and x/y focus offsets. The guide log (robofast.guider.guide_log) keeps
positions and fluxes; the stamps keep the pixels so all of it can be
measured again later.

Where a stamp sits on the detector is in every header, so a pixel's
detector position needs nothing but its own file. Pixel positions are
robofast's: 0-based, unbinned detector pixels, as in the guide log. A stamp
pixel at 0-based (column i, row j) is detector pixel
``(XORGSUBF + i, YORGSUBF + j)``. ``LTV1``/``LTV2`` (= minus the origin)
give the same in IRAF's 1-based physical coordinates, which ds9 shows.
``DETSEC`` (the NOAO keyword) is the stamp's place on the detector and
``DATASEC`` the guide window read, as legacy MINERVA's cameras wrote it
("Region of CCD read"): both 1-based, inclusive ``[x1:x2,y1:y2]``.

The stamp is ``size`` x ``size`` centred on the fiber, cut from the guide
window and clipped to it (smaller when the window is smaller or the fiber
is near its edge). The origin is the window the camera actually returned,
not the requested one.

Header keywords (besides the FITS structure): ``DATE-OBS``/``DATE-END``
(UTC exposure start/end), ``EXPTIME``, ``IMAGETYP`` = ``GUIDE``,
``TELESCOP`` (scope), ``NIGHT``, ``FRAMENO`` (the guider's frame index),
``XORGSUBF``/``YORGSUBF``, ``LTV1``/``LTV2``, ``DETSEC``, ``DATASEC``,
``WINX0``/``WINY0``/``WINNX``/``WINNY`` (the whole guide window), ``XBINNING``/``YBINNING`` (1),
``VALID`` (the loop's verdict), ``STARX``/``STARY``, ``SETPTX``/``SETPTY``,
``FIBERX``/``FIBERY``/``FIBERRAD``, ``STARFLUX``, ``STARFWHM``,
``FIBCNTS``, ``CORRX``/``CORRY`` (the controller's correction, pixels),
``PLTSCALE`` (arcsec/pixel), ``EGAIN`` (e-/ADU when known), ``ORIGIN``.
Unknown values are left out rather than written as NaN.

The files are written by a worker thread, so a slow disk never delays the
guide loop; while writing fails, stamps are kept (bounded by
``max_pending``) and written with the next batch.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from robofast.clock import NightRule

log = logging.getLogger(__name__)

__all__ = ["GuideStamps", "GuideStampsConfig", "StampRecord", "cut_stamp"]


def _sec(x0: int, y0: int, nx: int, ny: int) -> str:
    """An IRAF/NOAO section: 1-based, inclusive ``[x1:x2,y1:y2]``."""
    return f"[{int(x0) + 1}:{int(x0) + int(nx)},{int(y0) + 1}:{int(y0) + int(ny)}]"


@dataclass
class StampRecord:
    """One guide frame's stamp and what the loop knew about it (clock time)."""

    data: np.ndarray
    #: Detector pixel of ``data[0, 0]`` (0-based, unbinned).
    x0: int
    y0: int
    #: The whole guide window the camera returned.
    win: tuple[int, int, int, int]
    t_start: float
    t_end: float
    exposure: float
    index: int
    valid: bool
    star_x: float
    star_y: float
    setpoint_x: float
    setpoint_y: float
    fiber_x: float
    fiber_y: float
    fiber_radius: float
    flux: float
    fwhm: float
    fiber_counts: float
    corr_x: float
    corr_y: float
    gain: float | None = None


def cut_stamp(
    data: np.ndarray, roi_x: int, roi_y: int, cx: float, cy: float, size: int
) -> tuple[np.ndarray, int, int]:
    """A ``size`` x ``size`` cut of ``data`` (whose ``[0, 0]`` is detector
    pixel ``(roi_x, roi_y)``) centred on detector pixel ``(cx, cy)``,
    clipped to ``data``; returns (a copy of the cut, its detector origin)."""
    ny, nx = data.shape
    if not (math.isfinite(cx) and math.isfinite(cy)):
        cx, cy = roi_x + (nx - 1) / 2.0, roi_y + (ny - 1) / 2.0
    half = size // 2
    i0 = round(cx) - roi_x - half
    j0 = round(cy) - roi_y - half
    i0 = min(max(i0, 0), max(nx - size, 0))
    j0 = min(max(j0, 0), max(ny - size, 0))
    i1, j1 = min(i0 + size, nx), min(j0 + size, ny)
    return np.array(data[j0:j1, i0:i1], copy=True), roi_x + i0, roi_y + j0


@dataclass
class GuideStampsConfig:
    #: The telescope's data directory; stamps go to ``<dir>/<night>/``.
    dir: str
    #: Stamp side, pixels.
    size: int = 64
    interval: float = 5.0
    #: The night rule's keys (robofast.clock.NightRule); None: UTC.
    site: dict[str, Any] | None = None
    #: Stamps kept while they cannot be written (~8 kB each at 64 px).
    max_pending: int = 20_000

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> GuideStampsConfig:
        d = {k: v for k, v in d.items() if not k.startswith("_")}
        unknown = set(d) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"guide_stamps: unknown keys {sorted(unknown)}")
        if not d.get("dir"):
            raise ValueError("guide_stamps needs dir")
        c = cls(**d)
        if c.interval <= 0 or c.max_pending <= 0 or not 4 <= c.size <= 4096:
            raise ValueError("guide_stamps: interval, max_pending positive; size 4..4096")
        NightRule.from_site(c.site)  # raises on a bad rule
        return c


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")


class GuideStamps:
    """Drains a :class:`~robofast.guider.loop.Guider`'s ``stamp_frames``
    into one FITS file per stamp (module doc)."""

    def __init__(self, guider: Any, config: GuideStampsConfig) -> None:
        self.guider = guider
        self.config = config
        self.scope = guider.config.scope
        self.rule = NightRule.from_site(config.site)
        #: (night, unix t_start, unix t_end, record)
        self.pending: list[tuple[str, float, float, StampRecord]] = []
        self.written = 0
        self.failures = 0
        self.last_error: str | None = None
        self.last_file: str | None = None
        self._next: dict[str, int] = {}
        self._task: asyncio.Task | None = None

    def _drain(self) -> None:
        q = self.guider.stamp_frames
        if not q:
            return
        offset = time.time() - self.guider.clock.now()
        while q:
            r = q.popleft()
            t0, t1 = r.t_start + offset, r.t_end + offset
            self.pending.append((self.rule.name(datetime.fromtimestamp(t1, UTC)), t0, t1, r))
        del self.pending[: -self.config.max_pending]

    def night_dir(self, night: str) -> Path:
        return Path(self.config.dir) / night

    def _number(self, night: str, d: Path) -> int:
        """The next free frame number of ``night`` (after the highest there)."""
        n = self._next.get(night)
        if n is None:
            pat = re.compile(rf"^{re.escape(night)}\.{re.escape(self.scope)}\.guide\.(\d+)\.fits")
            got = [int(m[1]) for p in d.iterdir() if (m := pat.match(p.name))]
            n = max(got, default=0) + 1
        self._next[night] = n + 1
        return n

    def header(self, night: str, t0: float, t1: float, r: StampRecord) -> Any:
        from astropy.io import fits

        h = fits.Header()
        cards: list[tuple[str, Any, str]] = [
            ("IMAGETYP", "GUIDE", "guide-camera stamp around the fiber"),
            ("TELESCOP", self.scope, ""),
            ("NIGHT", night, "robofast night name"),
            ("FRAMENO", int(r.index), "guider frame index"),
            ("DATE-OBS", _iso(t0), "UTC exposure start"),
            ("DATE-END", _iso(t1), "UTC exposure end"),
            ("EXPTIME", float(r.exposure), "s"),
            ("XORGSUBF", int(r.x0), "detector x of stamp column 0 (0-based)"),
            ("YORGSUBF", int(r.y0), "detector y of stamp row 0 (0-based)"),
            ("LTV1", -float(r.x0), "IRAF physical = image - LTV"),
            ("LTV2", -float(r.y0), "IRAF physical = image - LTV"),
            ("LTM1_1", 1.0, ""),
            ("LTM2_2", 1.0, ""),
            ("DETSEC", _sec(r.x0, r.y0, r.data.shape[1], r.data.shape[0]), "stamp on the detector"),
            ("DATASEC", _sec(*r.win), "Region of CCD read (the guide window)"),
            ("WINX0", int(r.win[0]), "guide window origin x (0-based)"),
            ("WINY0", int(r.win[1]), "guide window origin y (0-based)"),
            ("WINNX", int(r.win[2]), "guide window width"),
            ("WINNY", int(r.win[3]), "guide window height"),
            ("XBINNING", 1, ""),
            ("YBINNING", 1, ""),
            ("VALID", bool(r.valid), "guide loop accepted the measurement"),
            ("STARX", r.star_x, "star centroid x, detector px (0-based)"),
            ("STARY", r.star_y, "star centroid y, detector px (0-based)"),
            ("SETPTX", r.setpoint_x, "setpoint x, detector px"),
            ("SETPTY", r.setpoint_y, "setpoint y, detector px"),
            ("FIBERX", r.fiber_x, "fiber x, detector px"),
            ("FIBERY", r.fiber_y, "fiber y, detector px"),
            ("FIBERRAD", r.fiber_radius, "fiber radius, px"),
            ("STARFLUX", r.flux, "star counts in the centroid aperture, ADU"),
            ("STARFWHM", r.fwhm, "px"),
            ("FIBCNTS", r.fiber_counts, "counts in the fiber footprint, ADU"),
            ("CORRX", r.corr_x, "controller correction x, px"),
            ("CORRY", r.corr_y, "controller correction y, px"),
            ("PLTSCALE", self.guider.config.plate_scale, "arcsec/px"),
            ("EGAIN", r.gain, "e-/ADU"),
            ("ORIGIN", "robofast", ""),
        ]
        for k, v, c in cards:
            if v is None or (isinstance(v, float) and not math.isfinite(v)):
                continue
            if isinstance(v, (float, np.floating)):
                v = round(float(v), 4)
            h[k] = (v, c)
        return h

    def _write(self, rows: list[tuple[str, float, float, StampRecord]], done: list[str]) -> None:
        """Write ``rows`` in order (in a worker thread), appending each file
        written to ``done``, so a failure part-way leaves the rest pending."""
        from astropy.io import fits

        for night, t0, t1, r in rows:
            d = self.night_dir(night)
            d.mkdir(parents=True, exist_ok=True)
            n = self._number(night, d)
            p = d / f"{night}.{self.scope}.guide.{n:06d}.fits"
            data = r.data
            if data.dtype.kind == "f" and np.all(np.isfinite(data)) and data.size:
                if data.min() >= 0 and data.max() <= 65535 and np.all(data == np.round(data)):
                    data = data.astype(np.uint16)
            hdu = fits.PrimaryHDU(data=data, header=self.header(night, t0, t1, r))
            tmp = p.with_suffix(".fits.part")
            hdu.writeto(tmp, overwrite=True)
            tmp.replace(p)
            done.append(str(p))

    async def flush(self) -> bool:
        """Write what is pending now; True if written (or nothing to write)."""
        self._drain()
        if not self.pending:
            return True
        rows = list(self.pending)
        done: list[str] = []
        work = asyncio.ensure_future(asyncio.to_thread(self._write, rows, done))
        ok = False
        try:
            await asyncio.shield(work)
            ok = True
        except asyncio.CancelledError:
            # The thread cannot be stopped: let it finish, so what it wrote is
            # counted and taken off pending. Otherwise stop()'s last flush
            # wrote the same stamps again under new numbers (duplicates).
            await asyncio.wait({work})
            raise
        except Exception as exc:
            self.failures += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.warning("guide stamps %s: %s", self.config.dir, self.last_error)
        finally:
            del self.pending[: len(done)]
            self.written += len(done)
            if done:
                self.last_file = done[-1]
        if ok:
            self.last_error = None
        return ok

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.interval)
            await self.flush()

    def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        with contextlib.suppress(Exception):
            async with asyncio.timeout(10):
                await self.flush()  # the last stamps

    def status(self) -> dict[str, Any]:
        return {
            "dir": self.config.dir,
            "written": self.written,
            "pending": len(self.pending) + len(self.guider.stamp_frames),
            "failures": self.failures,
            "last_error": self.last_error,
            "file": self.last_file,
        }
