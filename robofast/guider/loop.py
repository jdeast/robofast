"""The guide loop: acquire the star onto the fiber, then hold it there.

:class:`Guider` ties the parts together (docs/guider.md):

1. **Fiber.** The target pixel is configured, or located from a backlit
   fiber image (:meth:`Guider.locate_fiber`: the backlight on, one frame,
   the brightest blob's centroid, the backlight off).
2. **Acquire** (state ``acquiring``). A wide frame; the star nearest the
   fiber (or the brightest) is found. If it is farther than
   ``capture_radius`` pixels, the mount is offset to bring it in (through
   the mount's calibration), waiting ``coarse_settle``; repeated up to
   ``coarse_iterations`` times. A distance that grows instead of shrinking
   is the legacy "acquisition not converging" alarm (usually a wrong
   calibration or rotator angle) and fails the acquisition.

   **Rotation.** Each move also measures the camera's angle to the sky
   (:mod:`robofast.guider.rotation`): logged and checked against the
   configured angle every acquisition, applied only to rescue an
   acquisition that is visibly failing (that acquisition and its guiding).
3. **Guide** (state ``guiding``). A ``roi_size`` window around the target,
   ``exposure`` seconds per frame: centroid, controller, calibration,
   tip/tilt move, as fast as the camera delivers. Every frame records the
   **latency** from the end of its exposure to the moment its correction
   went on the wire. The offloader hands the tip/tilt's mean to the mount.
4. **Lost.** No valid star for ``lost_frames`` frames in a row, or its
   flux below ``lost_flux_fraction`` of the running reference, or the star
   leaving the window: state ``lost`` and an alarm, then back to
   acquisition. ``max_reacquire`` bounds the failures in a row (losses
   and acquisitions that find no star) before ``failed``; a star guided
   for ``reacquire_reset`` seconds before it is lost starts the count
   afresh, so a star that is reacquired and guided is never given up.

``mode`` ``"open"`` measures and reports without moving anything (for
commissioning and for checking a calibration); ``"closed"`` guides.

**Offset guiding** (:meth:`Guider.set_offset`; docs/offset_guiding.md):
the guider holds a guide star at the fiber plus the guide star's offset
from the science target (:class:`~robofast.guider.offset.OffsetGuide`),
so the target sits on the fiber; the setpoint is recomputed every
``update`` seconds (proper motion, differential refraction, field
rotation) without resetting the controller, and the centroider is a plain
one (the guide star is clear of the fiber hole).

Telemetry (:meth:`Guider.status`): the last frame, and over the last
``window`` frames the residual rms (pixels, and arcsec with a plate scale),
loop rate, latency (median, 95th percentile, max), flux, FWHM, tip/tilt
position and how much of its range is used. It is published, at most once
per ``publish_interval``, to a value registry (``<scope>.guide_*``, with
FITS keywords; design.md 3.8) and optionally to a Redis channel in
tres-guider's ``tracking_data`` format (:mod:`~robofast.guider.redis_pub`).

**Fiber flux** (``fiber_flux``; docs/kiwispec.md, "Flux from the FAU guide
frames"): every guide frame's background-subtracted counts inside the
fiber's footprint (:func:`fiber_counts`, a ``fiber_aperture`` radius around
the fiber pixel, the background from an annulus) go into the frame's record
(``fiber_counts``) and into :attr:`Guider.flux_frames`, which the guider
service reports to the spectrograph service for the spectrum's
flux-weighted midpoint. Behind a beamsplitter (MINERVA's FAU) this is the
light reaching the fiber's position, not the light coupled into it: a
relative flux.

**Guide log** (``guide_log``; :mod:`robofast.guider.guide_log`): every
guide frame's star position, setpoint, fiber position, star flux and
fiber counts go into :attr:`Guider.log_frames`, which the service writes
to a per-telescope file at the guide rate.

Alarms: ``star_lost``, ``tiptilt_limit``, ``residual_high``,
``offset_high`` (the star held off its setpoint: ``offset_alarm``),
``acquisition_failed``, ``not_converging``, ``device_error``; repeated
alarms within ``alarm_repeat`` seconds are counted, not duplicated.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import statistics
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from typing import Any

import numpy as np

from robofast.cancel import stop_task
from robofast.guider.base import (
    ROI,
    Alarm,
    Camera,
    Clock,
    Frame,
    GuiderError,
    Measurement,
    RealClock,
    TipTilt,
    range_fraction,
)
from robofast.guider.calibration import Calibration
from robofast.guider.centroid import (
    WindowedCOM,
    background_and_noise,
    find_stars,
    make_centroider,
)
from robofast.guider.controller import Controller, Gains
from robofast.guider.offload import Offloader
from robofast.guider.rotation import RotationMonitor
from robofast.transient import is_transient

log = logging.getLogger(__name__)

STATES = ("idle", "locating", "acquiring", "guiding", "lost", "failed", "stopped")


#: Acquisition measures at most SELECT_STARS candidates that are not hot
#: pixels, from the SELECT_SCAN brightest local maxima.
SELECT_STARS = 20
SELECT_SCAN = 400


def _hot_pixel(data: np.ndarray, col: int, row: int, bkg: float, fraction: float) -> bool:
    """Whether the brightest pixel near (col, row) holds more than
    ``fraction`` of the background-subtracted 3x3 flux around it."""
    h, w = data.shape
    r0, r1 = max(0, row - 2), min(h, row + 3)
    c0, c1 = max(0, col - 2), min(w, col + 3)
    win = data[r0:r1, c0:c1].astype(float) - bkg
    pr, pc = np.unravel_index(int(np.argmax(win)), win.shape)
    pr, pc = pr + r0, pc + c0
    box = data[max(0, pr - 1) : pr + 2, max(0, pc - 1) : pc + 2].astype(float) - bkg
    total = float(np.clip(box, 0, None).sum())
    return total > 0 and float(data[pr, pc]) - bkg > fraction * total


#: The largest fiber offset accepted (FAU pixels, each axis): a sweep is a
#: few pixels; anything this big is a typo, and would lose the star.
MAX_FIBER_OFFSET = 50.0


def _fiber_offset(v: Any) -> tuple[float, float]:
    """``[dx, dy]`` FAU pixels, finite and within :data:`MAX_FIBER_OFFSET`."""
    if v is None:
        return (0.0, 0.0)
    dx, dy = (float(a) for a in v)
    if not (math.isfinite(dx) and math.isfinite(dy)):
        raise ValueError(f"fiber_offset {v!r}: not finite")
    if max(abs(dx), abs(dy)) > MAX_FIBER_OFFSET:
        raise ValueError(f"fiber_offset {v!r}: over {MAX_FIBER_OFFSET} px")
    return (dx, dy)


def _plus(p: tuple[float, float], d: tuple[float, float]) -> tuple[float, float]:
    return (float(p[0]) + d[0], float(p[1]) + d[1])


@dataclass
class GuideConfig:
    #: Guide exposure (s) and camera gain (None: leave it).
    exposure: float = 0.02
    gain: float | None = None
    roi_size: int = 48
    #: Acquisition exposure and window (None: full frame).
    acq_exposure: float = 0.5
    acq_roi: tuple[int, int, int, int] | None = None
    #: The target pixel (the fiber); None until located.
    target: tuple[float, float] | None = None
    #: Where to put the star relative to the fiber pixel (``target``, or the
    #: located fiber), FAU pixels ``[dx, dy]``: the guide setpoint is the
    #: fiber pixel plus this (docs/guider.md, "Fiber offsets"). Default none.
    fiber_offset: tuple[float, float] = (0.0, 0.0)
    fiber_radius: float = 3.0
    #: The guide star's FWHM (pixels) for the annulus centroider's fit until
    #: it has measured it on a star clear of the hole (None: unknown).
    fwhm: float | None = None
    #: The guide-loop centroider (centroid.make_centroider); "annulus" uses
    #: the fiber position and radius.
    centroider: dict[str, Any] = field(default_factory=lambda: {"kind": "com"})
    gains: dict[str, float] = field(default_factory=dict)
    mode: str = "closed"
    #: Within this many pixels the fine loop takes over from the mount.
    capture_radius: float = 8.0
    coarse_iterations: int = 6
    coarse_settle: float = 2.0
    #: The sky-PA check of every acquisition (robofast.guider.rotation):
    #: moves of at least ``rotation_min_motion`` px are measured (scale
    #: within ``rotation_scale_range``, else probably another star); the
    #: star's position noise (below) sets the uncertainty; a disagreement
    #: over ``rotation_alarm`` deg and ``rotation_sigmas`` sigma is
    #: significant (``skypa_mismatch``);
    #: ``rotation_evidence_n`` significant acquisitions in a row that agree
    #: are evidence for a rotator home (``rotator_drift``); a move that left
    #: more than ``rotation_rescue_ratio`` of the distance (or went the wrong
    #: way) rescues that acquisition with the measured rotation, if
    #: significant.
    #: ``rotation_learn`` false: measure and report only, never rescue.
    #: The shake gate (JDE 2026-12-15): the star's position noise is the
    #: largest of ``rotation_jitter_px``, its scatter on the guide frames of
    #: the last ``rotation_noise_age`` s (else, when a significant rotation
    #: is claimed, on ``rotation_noise_frames`` repeated acquisition frames;
    #: 0: never take them) and the moves' fit residual; a move shorter than
    #: ``rotation_noise_ratio`` times it measures the angle worse than
    #: 1/ratio rad and is excluded (logged, counted toward nothing).
    rotation_learn: bool = True
    rotation_min_motion: float = 20.0
    rotation_scale_range: tuple[float, float] = (0.5, 2.0)
    rotation_alarm: float = 5.0
    rotation_sigmas: float = 3.0
    rotation_jitter_px: float = 1.5
    rotation_evidence_n: int = 3
    rotation_rescue_ratio: float = 0.5
    rotation_noise_ratio: float = 5.0
    rotation_noise_age: float = 600.0
    rotation_noise_frames: int = 3
    #: Acquisition picks the star nearest the target ("nearest"), the
    #: brightest ("brightest"), or the one at the target's catalog position
    #: in a plate solve of the acquisition frame ("catalog":
    #: :mod:`robofast.guider.identify`; with no solution, the brightest
    #: only if the field is unambiguous, else none). A star farther than
    #: ``max_star_distance`` pixels is not taken.
    select: str = "nearest"
    #: "catalog": the detected star must be within this many pixels of the
    #: predicted position.
    identify_tolerance: float = 10.0
    max_star_distance: float = 400.0
    #: Acquisition rejects a candidate whose brightest pixel holds more
    #: than this fraction of its 3x3 flux (background subtracted): a hot
    #: pixel, not a star. Integrated over a window, one hot pixel
    #: outshines a faint star, so "brightest" took one 1017 px from the
    #: fiber on T2's FAU (onsky 2026-12-11). A star of FWHM >= 2 px puts
    #: < 0.3 in its centre pixel. 1: off.
    hot_pixel_fraction: float = 0.5
    lost_frames: int = 10
    lost_flux_fraction: float = 0.2
    #: A guide frame with no star near its last position is searched whole
    #: (the guide window, ``roi_size``) before it counts as bad: a gust
    #: throws the star further than the centroider's few-pixel search, and
    #: in 25-40 mph gusts (MINERVA n20261213) it was then lost while still
    #: in the window. A candidate is taken only if it is not a hot pixel
    #: and its flux is within ``lost_flux_fraction`` of the reference
    #: (between that fraction and its inverse), so a brighter neighbour is
    #: not taken for the guide star. False: off.
    wide_search: bool = True
    #: Failed acquisitions and losses in a row before ``failed``. A star
    #: guided for at least ``reacquire_reset`` s before it is lost starts
    #: the count afresh, so the limit is on consecutive failures, not on
    #: losses over the night (MINERVA 2026-12-15: T4 lost its star four
    #: times in two hours, reacquiring and guiding up to 35 min after each,
    #: and failed on the fourth). A star found and lost again at once
    #: (clouds, a wrong star) still counts.
    max_reacquire: int = 3
    reacquire_reset: float = 60.0
    #: Ride-through (MINERVA 2026-12-11 04:54 MST: a ~30 s network blip
    #: failed all three guiders, and with them a 23 min spectrum): a
    #: transient device error (a timeout or transport error, robofast.
    #: transient) on the camera, tip/tilt or mount is retried every
    #: ``device_retry`` s, the state left as it was, for up to
    #: ``device_grace`` s from the first; then the loop fails as before. A
    #: definite error still fails at once. 0: off.
    device_grace: float = 60.0
    device_retry: float = 2.0
    #: Telemetry window (frames), alarm threshold on the residual rms
    #: (pixels), and the tip/tilt range fraction that raises a limit alarm.
    window: int = 200
    residual_alarm: float = 1.5
    limit_alarm: float = 0.95
    alarm_repeat: float = 60.0
    #: ``offset_high`` alarm (arcsec; needs ``plate_scale``; None: off): the
    #: star's mean offset from the setpoint, averaged over
    #: ``offset_alarm_window`` seconds of guide frames, stays above
    #: ``offset_alarm`` for ``offset_alarm_time`` seconds. A systematic
    #: offset costs RVs (2016-2020 MINERVA: T2 held stars 7-11" off its
    #: set point for months, T1/T2 a median 1.7" off after the legacy
    #: header stall), unlike the residual rms, which sees only jitter.
    offset_alarm: float | None = 1.5
    offset_alarm_time: float = 30.0
    offset_alarm_window: float = 10.0
    publish_interval: float = 1.0
    #: Arcsec per pixel, for telemetry in arcsec (optional).
    plate_scale: float | None = None
    #: Value registry scope (the telescope's name: "t2").
    scope: str = "guider"
    #: Measure the counts inside the fiber's footprint on every guide frame
    #: (module doc): an aperture of ``fiber_aperture`` pixels (default
    #: ``fiber_radius``) around the fiber pixel, less the median of the
    #: annulus ``fiber_annulus`` (inner, outer radius; default 2x and 3x
    #: the aperture).
    fiber_flux: bool = False
    fiber_aperture: float | None = None
    fiber_annulus: tuple[float, float] | None = None
    #: Keep every guide frame's row for the guide log (star and fiber
    #: positions, star flux, fiber counts: :attr:`Guider.log_frames`);
    #: turned on by the service's ``guide_log`` (robofast.guider.guide_log).
    guide_log: bool = False
    #: Keep a ``stamp_size``-pixel cut of every guide frame around the fiber
    #: (:attr:`Guider.stamp_frames`); turned on by the service's
    #: ``guide_stamps`` (robofast.guider.guide_stamps).
    guide_stamps: bool = False
    stamp_size: int = 64

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> GuideConfig:
        known = {f.name for f in fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"guide config: unknown keys {sorted(unknown)}")
        c = cls(**d)
        if c.target is not None:
            c.target = (float(c.target[0]), float(c.target[1]))
        c.fiber_offset = _fiber_offset(c.fiber_offset)
        if c.acq_roi is not None:
            c.acq_roi = tuple(int(v) for v in c.acq_roi)  # type: ignore[assignment]
        if c.mode not in ("closed", "open"):
            raise ValueError(f"mode {c.mode!r}: closed or open")
        if c.select not in ("nearest", "brightest", "catalog"):
            raise ValueError(f"select {c.select!r}: nearest, brightest or catalog")
        if not 0 < c.hot_pixel_fraction <= 1:
            raise ValueError("hot_pixel_fraction: 0 < fraction <= 1")
        if not (0 < c.exposure <= 60 and 0 < c.acq_exposure <= 600):
            raise ValueError("exposure times out of range")
        if not 8 <= c.roi_size <= 4096:
            raise ValueError("roi_size out of range")
        if c.offset_alarm is not None and c.offset_alarm <= 0:
            raise ValueError("offset_alarm must be positive (or null: off)")
        if c.offset_alarm_time < 0 or c.offset_alarm_window <= 0:
            raise ValueError("offset_alarm_time >= 0 and offset_alarm_window > 0")
        if c.fiber_annulus is not None:
            c.fiber_annulus = (float(c.fiber_annulus[0]), float(c.fiber_annulus[1]))
            if not 0 < c.fiber_annulus[0] < c.fiber_annulus[1]:
                raise ValueError("fiber_annulus: 0 < inner < outer")
        Gains.from_dict(c.gains)
        return c


@dataclass
class FrameRecord:
    t: float
    x: float
    y: float
    flux: float
    fwhm: float
    ex: float
    ey: float
    ux: float
    uy: float
    tt_a: float
    tt_b: float
    latency: float
    valid: bool = True
    #: Frame delivered -> command sent (the guider's own share).
    processing: float = math.nan
    #: Background-subtracted counts inside the fiber's footprint (fiber_flux).
    fiber_counts: float = math.nan


@dataclass
class GuideLogRow:
    """One guide frame for the guide log (robofast.guider.guide_log):
    where the star was, where it was held (the setpoint) and where the
    fiber is, in guide-camera pixels, and its light. Times are the
    guider's clock (the log converts them to Unix time)."""

    t_start: float
    t_end: float
    valid: bool
    star_x: float
    star_y: float
    setpoint_x: float
    setpoint_y: float
    fiber_x: float
    fiber_y: float
    #: The star's background-subtracted counts in the centroid aperture
    #: (FAU photometry) and its FWHM (pixels).
    flux: float
    fwhm: float
    #: Counts inside the fiber's footprint (NaN without ``fiber_flux``).
    fiber_counts: float


def fiber_counts(
    frame: Frame, x: float, y: float, radius: float, annulus: tuple[float, float] | None = None
) -> float | None:
    """Counts inside a ``radius``-pixel circle around detector pixel
    ``(x, y)``, less the median of the ``annulus`` (default 2x..3x the
    radius) times the aperture's pixel count. None when the annulus is not
    wholly inside the frame (the fiber is outside the window)."""
    r_in, r_out = annulus or (2 * radius, 3 * radius)
    data = frame.data
    cx, cy = x - frame.roi.x, y - frame.roi.y
    ny, nx = data.shape
    if cx - r_out < 0 or cy - r_out < 0 or cx + r_out > nx - 1 or cy + r_out > ny - 1:
        return None
    x0, x1 = math.floor(cx - r_out), math.ceil(cx + r_out) + 1
    y0, y1 = math.floor(cy - r_out), math.ceil(cy + r_out) + 1
    cut = np.asarray(data[y0:y1, x0:x1], dtype=float)
    yy, xx = np.mgrid[y0:y1, x0:x1]
    d = np.hypot(xx - cx, yy - cy)
    ap = d <= radius
    ring = (d >= r_in) & (d <= r_out)
    if not ap.any() or not ring.any():
        return None
    return float(cut[ap].sum() - np.median(cut[ring]) * ap.sum())


class Backlight:
    """Turns the fiber backlight on/off (``set(on)``); built by a backend in
    :data:`robofast.guider.hardware.BACKLIGHTS`."""

    def __init__(self, set_fn: Callable[[bool], Awaitable[None]]) -> None:
        self._set = set_fn

    async def set(self, on: bool) -> None:
        await self._set(on)


class Guider:
    """One guide camera and what it drives (module doc)."""

    def __init__(
        self,
        camera: Camera,
        config: GuideConfig,
        *,
        tiptilt: TipTilt | None = None,
        tt_cal: Calibration | None = None,
        mount: TipTilt | None = None,
        mount_cal: Calibration | None = None,
        offloader: Offloader | None = None,
        backlight: Backlight | None = None,
        clock: Clock | None = None,
        registry: Any = None,
        publisher: Any = None,
    ) -> None:
        self.camera = camera
        self.config = config
        self.tiptilt = tiptilt
        self.tt_cal = tt_cal
        self.mount = mount
        self.mount_cal = mount_cal
        #: Optional ``async () -> Calibration | None``: the mount calibration
        #: of the moment (alt-az field rotation: robofast.guider.skypa),
        #: asked before every acquisition move.
        self.mount_cal_source: Any = None
        #: Awaited once at the start of the next run, before its first
        #: acquisition frame (the service's pointing offset), then cleared.
        self.pre_acquire: Any = None
        self.offloader = offloader
        self.backlight = backlight
        self.clock = clock or RealClock()
        self.registry = registry
        self.publisher = publisher
        self.controller = Controller(Gains.from_dict(config.gains))
        #: The fiber pixel (configured, located or set), without
        #: ``fiber_offset``: the setpoint is this plus the offset.
        self.fiber_nominal: tuple[float, float] | None = config.target
        config.fiber_offset = _fiber_offset(config.fiber_offset)
        if config.target is not None:
            config.target = _plus(config.target, config.fiber_offset)
            self.controller.set_target(*config.target)
        self.state = "idle"
        self.reason = ""
        self.records: deque[FrameRecord] = deque(maxlen=max(config.window, 10))
        #: Fiber flux not yet reported: (t_start, t_end, counts), clock time.
        self.flux_frames: deque[tuple[float, float, float]] = deque(maxlen=20000)
        #: Guide-log rows not yet written (``guide_log``): one per guide
        #: frame, clock time (:class:`GuideLogRow`).
        self.log_frames: deque[GuideLogRow] = deque(maxlen=20000)
        #: Guide stamps not yet written (``guide_stamps``): one per guide
        #: frame, clock time (robofast.guider.guide_stamps.StampRecord).
        self.stamp_frames: deque[Any] = deque(maxlen=20000)
        #: The ``offset_high`` watch: recent (t, ex, ey) of valid guide
        #: frames, the mean offset over ``offset_alarm_window`` (arcsec;
        #: NaN until known) and since when it has been above the alarm.
        self._offsets: deque[tuple[float, float, float]] = deque()
        self.offset_arcsec = math.nan
        self._offset_high_since: float | None = None
        self.alarms: deque[Alarm] = deque(maxlen=50)
        self.last: Measurement | None = None
        self.frames = 0
        self.reacquisitions = 0
        #: Guide frames whose star was found by the wide search (GuideConfig.wide_search).
        self.wide_finds = 0
        self.acquired_at: float | None = None
        #: The pointing sample of this start (docs/pointing_model.md,
        #: "Acquisition samples"): the first acquisition frame with a star,
        #: measured and never applied. ``acq_context`` is what the caller
        #: knows that the loop does not (target RA/Dec, port, a pointing
        #: offset), copied into it.
        self.acq_sample: dict[str, Any] | None = None
        self.acq_context: dict[str, Any] = {}
        self._sample_open = False
        self._acq_started: float | None = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._last_publish = -math.inf
        self.offset: Any = None
        self._centroider = self._make_centroider()
        self._ref_flux: float | None = None
        self._roi: ROI | None = None
        self.on_state: Callable[[str, str], None] | None = None
        #: For ``select: "catalog"``: the target's pixel from a plate solve
        #: of a frame (:func:`~robofast.guider.identify.catalog_identifier`),
        #: and whether brightest-star acquisition is safe without one.
        self.identify: Callable[[Frame], tuple[float, float] | None] | None = None
        self.unambiguous = False
        #: The acquisition cascade for this start (docs/acquisition.md;
        #: :class:`~robofast.guider.acquire.Acquirer`): when set, it alone
        #: decides which star is the target, whatever ``select`` says.
        self.acquirer: Any = None
        #: Where the last acquisition frame put the target (None: unsolved).
        self.identified: tuple[float, float] | None = None
        self._why = ""
        #: Since when (guider clock) transient device errors are being
        #: ridden through (GuideConfig.device_grace); None: none.
        self._outage_since: float | None = None
        #: Offset guiding (:meth:`set_offset`): the setpoint model, the
        #: fiber pixel it is measured from, clock time -> UTC, the last
        #: solution and when the setpoint is next recomputed.
        self.fiber: tuple[float, float] | None = None
        self._utc_at: Callable[[float], datetime] | None = None
        self.offset_info: dict[str, Any] | None = None
        self._offset_due = math.inf
        #: The sky-PA check (module doc, "Rotation"), and what an acquisition
        #: is doing (the reason stays empty until it ends).
        self.rotation = RotationMonitor(self.config, self.alarm)
        self.progress = ""

    # -- configuration --------------------------------------------------------------

    @property
    def fine(self) -> TipTilt | None:
        """What the fine loop moves: the tip/tilt, else the mount."""
        return self.tiptilt if self.tiptilt is not None else self.mount

    @property
    def fine_cal(self) -> Calibration | None:
        if self.tiptilt is not None:
            return self.tt_cal
        return self._corrected(self.mount_cal)

    # -- the sky-PA check -------------------------------------------------------------

    def rotation_status(self) -> dict[str, Any]:
        return self.rotation.status()

    def reset_rotation(self) -> None:
        """A newly measured mount calibration: nothing measured before applies."""
        self.rotation.clear()

    def rotator_homed(self) -> None:
        """The rotator was homed: check the next acquisition's angle."""
        self.rotation.homed()

    def _corrected(self, cal: Calibration | None) -> Calibration | None:
        """``cal`` with what the sky-PA check applies (a rescue, an
        override): the star moves by ``C @ M @ d`` for a device move ``d``."""
        z = self.rotation.correction()
        if cal is None or z == 1:
            return cal
        c = np.array([[z.real, -z.imag], [z.imag, z.real]])
        return dataclasses.replace(cal, matrix=(c @ cal.m).tolist())

    def _make_centroider(self) -> Any:
        c = self.config
        spec = dict(c.centroider or {"kind": "com"})
        if self.offset is not None:
            # The guide star is clear of the fiber: no hole to model.
            return WindowedCOM() if spec.get("kind") == "annulus" else make_centroider(spec)
        fiber = None if c.target is None else (c.target[0], c.target[1], c.fiber_radius)
        if spec.get("kind") == "annulus":
            if fiber is None:
                return WindowedCOM()
            if c.fwhm is not None:
                spec.setdefault("fwhm", c.fwhm)
        return make_centroider(spec, fiber)

    def set_target(self, x: float, y: float) -> None:
        """Move the target (setpoint) without resetting the controller."""
        prev = self.config.target
        if prev is None or math.hypot(x - prev[0], y - prev[1]) > 1.0:
            self._reset_offset_watch()  # a new setpoint, not offset guiding's small updates
        self.config.target = (float(x), float(y))
        self.controller.set_target(x, y)
        self._centroider = self._make_centroider()
        if self._roi is not None and not self._roi.contains(x, y, margin=4):
            self._roi = ROI.centred(x, y, self.config.roi_size, self.camera.sensor)

    def set_fiber(self, x: float, y: float) -> None:
        """The fiber pixel is (x, y): the setpoint becomes it plus
        ``fiber_offset`` (offset guiding: the base of its setpoint)."""
        self.fiber_nominal = (float(x), float(y))
        self._apply_fiber_offset()

    def set_fiber_offset(self, dx: float, dy: float) -> dict[str, Any]:
        """Put the star ``(dx, dy)`` FAU pixels from the fiber pixel (works
        while guiding: the setpoint moves, the controller is kept)."""
        self.config.fiber_offset = _fiber_offset((dx, dy))
        if self.fiber_nominal is None:
            raise GuiderError("no fiber pixel: configure it or locate the fiber")
        self._apply_fiber_offset()
        return self.fiber_state()

    def _apply_fiber_offset(self) -> None:
        if self.fiber_nominal is None:
            return
        fiber = _plus(self.fiber_nominal, self.config.fiber_offset)
        if self.offset is not None:
            self.fiber = fiber
            self._update_offset(force=True)
        else:
            self.set_target(*fiber)

    def fiber_state(self) -> dict[str, Any]:
        """The fiber pixel, the offset and the setpoint (status, sidecar)."""
        c = self.config
        return {
            "fiber_nominal": list(self.fiber_nominal) if self.fiber_nominal else None,
            "fiber_offset": list(c.fiber_offset),
            "target": list(c.target) if c.target else None,
        }

    # -- offset guiding ----------------------------------------------------------------

    def set_offset(self, offset: Any, utc_at: Callable[[float], datetime]) -> dict[str, Any]:
        """Guide on an offset star (module doc): ``offset`` an
        :class:`~robofast.guider.offset.OffsetGuide`, ``utc_at`` maps
        the guider's clock to UTC. The current target pixel is the fiber.
        Returns the setpoint's solution."""
        if self.running:
            raise GuiderError("stop guiding before changing the guide star")
        fiber = self.fiber if self.fiber is not None else self.config.target
        if fiber is None:
            raise GuiderError("no fiber pixel: configure it or locate the fiber")
        self.fiber = (float(fiber[0]), float(fiber[1]))
        self.offset = offset
        self._utc_at = utc_at
        self._offset_due = -math.inf
        return self._update_offset(force=True)

    def clear_offset(self) -> None:
        """Back to guiding on the target itself, at the fiber."""
        fiber, self.fiber = self.fiber, None
        self.offset = self._utc_at = self.offset_info = None
        self._offset_due = math.inf
        if fiber is not None:
            self.set_target(*fiber)

    def _update_offset(self, force: bool = False) -> dict[str, Any]:
        """Recompute the offset setpoint if due (keeps the controller)."""
        now = self.clock.now()
        if self.offset is None or (not force and now < self._offset_due):
            return self.offset_info or {}
        assert self.fiber is not None and self._utc_at is not None
        sol = self.offset.solve(self._utc_at(now))
        x = self.fiber[0] + sol["pixels"][0]
        y = self.fiber[1] + sol["pixels"][1]
        sol["setpoint"] = [round(x, 3), round(y, 3)]
        prev = self.config.target
        self.set_target(x, y)
        self.offset_info = sol
        self._offset_due = now + max(float(self.offset.update), 0.1)
        if force or prev is None or math.hypot(x - prev[0], y - prev[1]) > 0.05:
            log.info(
                'guider %s: offset star at %+.1f" E %+.1f" N of the target -> setpoint'
                " %.2f, %.2f (refraction %s arcsec, PA %.2f)",
                self.config.scope,
                sol["east"],
                sol["north"],
                x,
                y,
                sol.get("refraction", "not computed"),
                sol["pa"],
            )
        return sol

    def set_gains(self, gains: dict[str, float]) -> None:
        merged = {**self.controller.gains.as_json(), **gains}
        merged = {k: (math.inf if v is None else v) for k, v in merged.items()}
        self.controller.set_gains(Gains.from_dict(merged))
        self.config.gains = {k: v for k, v in merged.items() if math.isfinite(v)}

    def set_mode(self, mode: str) -> None:
        if mode not in ("closed", "open"):
            raise ValueError(f"mode {mode!r}: closed or open")
        self.config.mode = mode

    def set_roi_size(self, size: int) -> None:
        if not 8 <= size <= 4096:
            raise ValueError("roi_size out of range")
        self.config.roi_size = int(size)
        if self._roi is not None and self.config.target is not None:
            self._roi = ROI.centred(*self.config.target, size, self.camera.sensor)

    # -- state and alarms -----------------------------------------------------------

    def _set_state(self, state: str, reason: str = "") -> None:
        if state != self.state:
            log.info("guider %s: %s -> %s %s", self.config.scope, self.state, state, reason)
        self.state = state
        self.reason = reason
        if self.on_state is not None:
            self.on_state(state, reason)
        self._publish(force=True)

    def alarm(self, kind: str, message: str, **extra: Any) -> None:
        now = self.clock.now()
        for a in reversed(self.alarms):
            if a.kind == kind and now - a.t < self.config.alarm_repeat:
                a.count += 1
                a.message = message
                return
        log.warning("guider %s alarm %s: %s", self.config.scope, kind, message)
        self.alarms.append(
            Alarm(kind, message, now, datetime.now(UTC).isoformat(timespec="seconds"), extra=extra)
        )

    # -- control --------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            raise GuiderError("already guiding")
        if self.config.target is None:
            raise GuiderError("no target pixel: configure it or locate the fiber")
        if self.fine is None:
            raise GuiderError("nothing to guide with (no tip/tilt and no mount)")
        if self.fine_cal is None and self.config.mode == "closed":
            raise GuiderError(f"{self.fine.name} is not calibrated")
        self._stop.clear()
        self.reacquisitions = 0
        self.wide_finds = 0
        self.acq_sample = None
        self._sample_open = True
        self._acq_started = self.clock.now()
        self._set_state("acquiring", "starting")
        self._task = asyncio.create_task(self._run(), name=f"guider-{self.config.scope}")

    async def stop(self, reason: str = "requested", timeout: float = 5.0) -> bool:
        """Stop the loop; True once it has stopped (bounded)."""
        self._stop.set()
        task = self._task
        # Bounded, passing our own cancellation on (robofast.cancel).
        await stop_task(task, timeout)
        stopped = task is None or task.done()
        if self.state != "failed":
            self._set_state("stopped", reason)
        return stopped

    async def wait_state(self, states: tuple[str, ...], timeout: float) -> str:
        """Wait (on the guider's clock) until the state is one of ``states``."""
        deadline = self.clock.now() + timeout
        while self.state not in states:
            if self.clock.now() > deadline:
                raise TimeoutError(f"guider still {self.state} after {timeout} s")
            await self.clock.sleep(0.01)
        return self.state

    # -- fiber ------------------------------------------------------------------------

    async def locate_fiber(self) -> tuple[float, float]:
        """Find the fiber in a backlit frame and make it the target."""
        if self.running:
            raise GuiderError("stop guiding before locating the fiber")
        if self.backlight is None:
            raise GuiderError("no backlight configured")
        self.clear_offset()
        self._set_state("locating")
        try:
            await self.backlight.set(True)
            try:
                frame = await self.camera.expose(self.config.acq_exposure, self._acq_roi(), None)
            finally:
                await self.backlight.set(False)
            stars = find_stars(frame.data, nsigma=10.0, max_stars=1)
            if not stars:
                raise GuiderError("no backlit fiber in the frame")
            c, r, _ = stars[0]
            m = WindowedCOM(radius=max(3 * self.config.fiber_radius, 4.0)).measure(
                frame, (c + frame.roi.x, r + frame.roi.y)
            )
            if not m.valid:
                raise GuiderError(f"backlit fiber: {m.reason}")
        except Exception as exc:
            self._set_state("idle", f"fiber not located: {exc}")
            raise
        self.set_fiber(m.x, m.y)
        self._set_state("idle", f"fiber at {m.x:.2f}, {m.y:.2f}")
        return (m.x, m.y)

    # -- the loop ---------------------------------------------------------------------

    def _acq_roi(self) -> ROI | None:
        a = self.config.acq_roi
        return ROI(*a) if a is not None else None

    async def _run(self) -> None:
        try:
            if self.tiptilt is not None and self.config.mode == "closed":
                await self.tiptilt.home()
            hook, self.pre_acquire = self.pre_acquire, None
            if hook is not None:
                try:
                    await hook()
                except Exception as exc:  # acquire without it
                    log.warning("guider %s: before acquiring: %r", self.config.scope, exc)
            attempts = 0
            while not self._stop.is_set():
                try:
                    star = await self._acquire()
                except Exception as exc:
                    if await self._ride_through(exc):
                        continue  # acquire again, the attempt not counted
                    raise
                self._device_ok()
                if self._stop.is_set():
                    return
                if star is None:
                    attempts += 1
                    if attempts > self.config.max_reacquire:
                        self.alarm("acquisition_failed", self.reason or "no star")
                        self._set_state("failed", f"acquisition failed: {self.reason}")
                        return
                    continue
                started = self.clock.now()
                why = await self._guide(star)
                if why is None:
                    return
                self.alarm("star_lost", why)
                self._set_state("lost", why)
                self.reacquisitions += 1
                if self.clock.now() - started >= self.config.reacquire_reset:
                    attempts = 0  # it guided: a fresh loss, not a run of failures
                attempts += 1
                if attempts > self.config.max_reacquire:
                    self._set_state("failed", f"star lost {attempts} times: {why}")
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("guider %s", self.config.scope)
            self.alarm("device_error", f"{type(exc).__name__}: {exc}")
            self._set_state("failed", f"{type(exc).__name__}: {exc}")

    async def _ride_through(self, exc: BaseException) -> bool:
        """Whether to ride through ``exc`` (GuideConfig.device_grace): a
        transient device error within the grace waits ``device_retry`` and
        says True (try again); anything else, or the grace spent, False."""
        c = self.config
        if self._stop.is_set() or c.device_grace <= 0 or not is_transient(exc):
            return False
        now = self.clock.now()
        if self._outage_since is None:
            self._outage_since = now
            log.warning(
                "guider %s: %s: %s; riding through for up to %.0f s",
                self.config.scope,
                self.state,
                f"{type(exc).__name__}: {exc}",
                c.device_grace,
            )
            self.alarm("device_blip", f"{type(exc).__name__}: {exc}")
        elif now - self._outage_since > c.device_grace:
            log.warning(
                "guider %s: device errors for %.0f s (grace %.0f s)",
                self.config.scope,
                now - self._outage_since,
                c.device_grace,
            )
            return False
        await self.clock.sleep(c.device_retry)
        return not self._stop.is_set()

    def _device_ok(self) -> None:
        """The devices answer again (after :meth:`_ride_through`)."""
        if self._outage_since is not None:
            log.warning(
                "guider %s: devices answer again after %.1f s",
                self.config.scope,
                self.clock.now() - self._outage_since,
            )
            self._outage_since = None

    def _select(self, frame: Frame, hint: tuple[float, float] | None = None) -> Measurement | None:
        c = self.config
        assert c.target is not None
        tx, ty = c.target
        mode = c.select
        if self.acquirer is not None:
            if hint is None:
                last = self.acquirer.last or {}
                self._why = f"target not identified ({last.get('method')}: {last.get('reason')})"
                return None
            mode = "hint"
        elif mode == "catalog":
            if hint is not None:
                mode = "hint"
            elif self.unambiguous:
                mode = "brightest"
            else:
                self._why = "target not identified (no plate solution; field ambiguous)"
                return None
        # Hot pixels are rejected before the candidate count, not after:
        # a long acquisition frame has dozens of hot pixels brighter than
        # a faint star's smoothed peak, and they filled all 20 places, so
        # a clear star 234 px from the fiber went unseen ("no star found",
        # HIP47741 at 15 s on T4, onsky 2026-12-11).
        cands = find_stars(frame.data, nsigma=5.0, max_stars=SELECT_SCAN)
        best: tuple[float, Measurement] | None = None
        near_hole = c.fiber_radius * 2 + 6
        bkg = float(np.median(frame.data)) if c.hot_pixel_fraction < 1 else 0.0
        taken = 0
        for col, row, _peak in cands:
            if c.hot_pixel_fraction < 1 and _hot_pixel(
                frame.data, int(col), int(row), bkg, c.hot_pixel_fraction
            ):
                continue
            taken += 1
            if taken > SELECT_STARS:
                break
            x, y = col + frame.roi.x, row + frame.roi.y
            if math.hypot(x - tx, y - ty) < near_hole and self._centroider.name == "annulus":
                m = self._centroider.measure(frame, (x, y))
            else:
                m = WindowedCOM().measure(frame, (x, y))
            if not m.valid:
                continue
            learn = getattr(self._centroider, "learn", None)
            if learn is not None:
                learn(m)  # the seeing, from a star clear of the fiber
            d = math.hypot(m.x - tx, m.y - ty)
            if d > c.max_star_distance:
                continue
            if mode == "hint":
                assert hint is not None
                dh = math.hypot(m.x - hint[0], m.y - hint[1])
                if dh > c.identify_tolerance:
                    continue
                key = dh
            else:
                key = d if mode == "nearest" else -m.flux
            if best is None or key < best[0]:
                best = (key, m)
        if best is None and mode == "hint":
            self._why = "no star at the target's catalog position"
        return None if best is None else best[1]

    async def _acquire(self) -> Measurement | None:
        """One acquisition attempt, then its sky-PA check."""
        self.rotation.begin(self._guide_noise())
        try:
            return await self._acquire_steps()
        finally:
            extra = (self.mount_cal.extra if self.mount_cal is not None else None) or {}
            rec = self.rotation.end(
                {
                    "scope": self.config.scope,
                    "port": None if self.mount_cal is None else self.mount_cal.port,
                    "skypa": extra.get("skypa"),
                    "parang": extra.get("parang"),
                    "rotator": extra.get("rotator"),
                }
            )
            if rec is not None:
                log.info(
                    "guider %s: sky PA check: %+.2f +- %.2f deg (%d moves, largest %.0f px,"
                    " scale %.3f; noise %.1f px from %s, %d moves excluded)%s%s%s%s",
                    self.config.scope,
                    rec["theta_deg"],
                    rec["sigma_deg"],
                    rec["moves"],
                    rec["largest_move_px"],
                    rec["scale"],
                    rec["noise_px"],
                    rec["noise_source"],
                    rec["excluded_moves"],
                    f"; measured {rec['skypa_measured_deg']} vs configured"
                    f" {rec['skypa_config_deg']} deg, rotator {rec.get('rotator')}"
                    if "skypa_config_deg" in rec
                    else "",
                    " SIGNIFICANT" if rec["significant"] else "",
                    " EXCLUDED (moves not large against the star's shake)"
                    if rec["excluded"]
                    else "",
                    " (rescued)" if rec["rescued"] else "",
                )

    def _guide_noise(self) -> float | None:
        """The star's position scatter (px rms, both axes) on the valid
        guide frames of the last ``rotation_noise_age`` s (None: fewer than
        five): the shake the next acquisition's moves are measured
        against (robofast.guider.rotation)."""
        since = self.clock.now() - self.config.rotation_noise_age
        recs = [r for r in self.records if r.valid and r.t >= since]
        if len(recs) < 5:
            return None
        ex = np.array([r.ex for r in recs])
        ey = np.array([r.ey for r in recs])
        return float(np.sqrt(ex.var() + ey.var()))

    async def _repeat_noise(self, m: Measurement) -> None:
        """A significant rotation is claimed and the shake is unknown: take
        ``rotation_noise_frames`` more frames without moving, ``coarse_settle``
        apart like the moves' frames (shake seconds apart is correlated), and
        measure the star's scatter on them and ``m``
        (robofast.guider.rotation)."""
        c = self.config
        xs, ys = [m.x], [m.y]
        for _ in range(c.rotation_noise_frames):
            if self._stop.is_set():
                return
            await self.clock.sleep(c.coarse_settle)
            frame = await self.camera.expose(c.acq_exposure, self._acq_roi(), c.gain)
            if isinstance(self.clock, RealClock):
                got = await asyncio.to_thread(self._same_star, frame, m)
            else:
                got = self._same_star(frame, m)
            if got is not None:
                xs.append(got.x)
                ys.append(got.y)
        if len(xs) < 2:
            return
        noise = float(np.sqrt(np.var(xs, ddof=1) + np.var(ys, ddof=1)))
        self.rotation.set_noise(noise, f"{len(xs)} repeated frames")
        log.info(
            "guider %s: the star's scatter on %d repeated frames: %.1f px rms",
            c.scope,
            len(xs),
            noise,
        )

    def _same_star(self, frame: Frame, m: Measurement) -> Measurement | None:
        """The star nearest ``m`` in ``frame`` whose flux is within
        ``lost_flux_fraction`` of its (None: none)."""
        c = self.config
        try:
            data = np.asarray(frame.data)
            bkg, _ = background_and_noise(data.astype(float, copy=False))
            cands = find_stars(data, nsigma=5.0, max_stars=SELECT_STARS)
            gx, gy = m.x - frame.roi.x, m.y - frame.roi.y
            cands.sort(key=lambda s: (s[0] - gx) ** 2 + (s[1] - gy) ** 2)
            for x, y, _ in cands:
                if _hot_pixel(data, int(x), int(y), bkg, c.hot_pixel_fraction):
                    continue
                got = WindowedCOM().measure(frame, (x + frame.roi.x, y + frame.roi.y))
                if not got.valid:
                    continue
                if m.flux > 0 and not (
                    c.lost_flux_fraction * m.flux <= got.flux <= m.flux / c.lost_flux_fraction
                ):
                    continue
                return got
        except Exception as exc:  # measuring the shake must never stop acquiring
            log.warning("guider %s: repeated frame: %r", c.scope, exc)
        return None

    async def _acquire_steps(self) -> Measurement | None:
        c = self.config
        assert c.target is not None
        self._set_state("acquiring")
        prev: float | None = None
        worse = 0
        exposure = c.acq_exposure
        retried = False
        self.progress = "first frame"
        #: The star before the last move and where that move should take it.
        moved: tuple[Measurement, np.ndarray] | None = None
        for i in range(c.coarse_iterations + 1):
            if self._stop.is_set():
                return None
            frame = await self.camera.expose(exposure, self._acq_roi(), c.gain)
            hint = None
            if self.acquirer is not None:
                if isinstance(self.clock, RealClock):
                    hint = await asyncio.to_thread(self.acquirer, frame)
                else:
                    hint = self.acquirer(frame)
                self.identified = hint
                longer = self.acquirer.config.retry_exposure
                if hint is None and longer and not retried:
                    retried = True
                    exposure = float(longer)
                    log.info("acquisition: retrying with a %.1f s exposure", exposure)
                    continue
            elif c.select == "catalog" and self.identify is not None:
                if isinstance(self.clock, RealClock):
                    hint = await asyncio.to_thread(self.identify, frame)
                else:  # simulated time: compute costs none (VirtualClock)
                    hint = self.identify(frame)
                self.identified = hint
            self._why = "no star found"
            if isinstance(self.clock, RealClock):
                # Star finding on a full acquisition frame: off the event
                # loop, which must keep answering the service's HTTP API.
                m = await asyncio.to_thread(self._select, frame, hint)
            else:
                m = self._select(frame, hint)
            if m is None:
                self.reason = self._why
                self.progress = f"step {i}: {self._why}"
                moved = None  # the next star found is not known to be this one
                await self.clock.sleep(0)
                continue
            off = np.array(c.target) - np.array([m.x, m.y])
            dist = float(np.hypot(*off))
            refreshed = False
            if self._sample_open and self.acq_sample is None:
                # The live sky PA for the sample (read only). Its failure
                # here fails nothing: the move below reads it again, as before.
                try:
                    await self._refresh_mount_cal()
                    refreshed = True
                except Exception as exc:
                    log.warning("guider %s: sample sky PA: %r", c.scope, exc)
                self._take_sample(i, frame, exposure, m, off)
            rescued = None
            if moved is not None:
                before, predicted = moved
                used = self.rotation.step(
                    complex(predicted[0], predicted[1]), complex(m.x - before.x, m.y - before.y)
                )
                if self.rotation.needs_noise():
                    # Before acting on it: is it the rotation or the shake?
                    await self._repeat_noise(m)
                    used = used and self.rotation.passes(float(np.hypot(*predicted)))
                if used and prev is not None and prev > 0:
                    rescued = self.rotation.maybe_rescue(dist / prev, dist > prev)
            moved = None
            est = self.rotation.estimate()
            self.progress = f"step {i}: star {dist:.1f} px from the target" + (
                f" (sky PA {est['theta_deg']:+.1f} +- {est['sigma_deg']:.1f} deg"
                f"{', rescued' if self.rotation.rescued else ''})"
                if est
                else ""
            )
            if dist <= c.capture_radius:
                self._ref_flux = None
                self.acquired_at = self.clock.now()
                self._close_sample(i)
                return m
            if rescued is not None:
                worse = 0  # that move used the calibration it has just corrected
            elif prev is not None and dist > 0.8 * prev:
                # Twice no real progress, or once clearly the wrong way.
                worse += 2 if dist > 1.5 * prev else 1
                if worse >= 2:
                    self.alarm(
                        "not_converging",
                        f"acquisition not converging ({prev:.1f} -> {dist:.1f} px):"
                        " check the mount calibration (rotator angle)",
                    )
                    self.reason = "not converging"
                    return None
            prev = dist
            if self.mount is None or self.mount_cal is None or c.mode != "closed":
                self.reason = f"star {dist:.1f} px from the target and no calibrated mount"
                return None
            if not refreshed:
                await self._refresh_mount_cal()
            cal = self._corrected(self.mount_cal)
            assert cal is not None
            move = cal.to_device(off)
            notes = self.mount_cal.notes if (self.mount_cal.notes or "").startswith("live") else ""
            log.info(
                "acquire %d: star at %.1f, %.1f, %.1f px away (dx %.1f, dy %.1f); %s;"
                " mount %.2f, %.2f%s",
                i,
                m.x,
                m.y,
                dist,
                off[0],
                off[1],
                f"sky PA {est['theta_deg']:+.1f} +- {est['sigma_deg']:.1f} deg"
                f"{' (rescue applied)' if self.rotation.rescued else ''}"
                if est
                else "sky PA not measured yet",
                move[0],
                move[1],
                f"; {notes}" if notes else "",
            )
            await self.mount.move_by(float(move[0]), float(move[1]))
            moved = (m, off)  # the move is meant to take the star onto the target
            await self.clock.sleep(c.coarse_settle)
        self.reason = self.reason or "did not converge"
        return None

    async def _refresh_mount_cal(self) -> None:
        if self.mount_cal_source is not None:
            live = await self.mount_cal_source()
            if live is not None:
                self.mount_cal = live

    def _take_sample(
        self, i: int, frame: Frame, exposure: float, m: Measurement, off: np.ndarray
    ) -> None:
        """The pointing sample of this start: where the first acquisition
        frame put the star, and the correction it called for. Measured
        only: nothing here moves anything. Never raises."""
        try:
            c = self.config
            cal = self.mount_cal
            move = None if cal is None else [float(v) for v in cal.to_device(off)]
            ps = c.plate_scale or (None if cal is None else cal.plate_scale)
            centre = None
            if c.acq_roi is None:
                h, w = frame.data.shape
                centre = [frame.roi.x + w / 2.0, frame.roi.y + h / 2.0]
            extra = {} if cal is None else dict(getattr(cal, "extra", None) or {})
            assert c.target is not None
            self.acq_sample = {
                "when": datetime.now(UTC).isoformat(timespec="seconds"),
                "scope": c.scope,
                "frame_index": i,
                "exposure": float(exposure),
                "star_px": [float(m.x), float(m.y)],
                "target_px": [float(c.target[0]), float(c.target[1])],
                "offset_px": [float(off[0]), float(off[1])],
                "chip_centre_px": centre,
                "roi": [frame.roi.x, frame.roi.y, frame.roi.width, frame.roi.height],
                "flux": float(m.flux),
                "plate_scale": ps,
                # The mount move that puts the star on the target pixel, in
                # the calibration's units (arcsec east, north with a live
                # sky PA): the pointing correction this frame measured.
                "correction": move,
                "correction_units": None if cal is None else cal.units,
                "sky_pa": {k: extra[k] for k in extra if isinstance(extra[k], int | float)} or None,
                **self.acq_context,
            }
        except Exception as exc:  # a sample is never worth a failed acquisition
            log.warning("guider %s: pointing sample not taken: %r", self.config.scope, exc)

    def _close_sample(self, i: int) -> None:
        if not self._sample_open:
            return
        self._sample_open = False
        if self.acq_sample is None:
            return
        self.acq_sample["converged"] = True
        self.acq_sample["iterations"] = i
        if self._acq_started is not None:
            self.acq_sample["seconds_to_capture"] = round(self.clock.now() - self._acq_started, 2)

    async def _guide(self, star: Measurement) -> str | None:
        """Guide until stopped (None) or the star is lost (the reason)."""
        c = self.config
        assert c.target is not None
        self.controller.reset()
        self.controller.set_target(*c.target)
        self._roi = ROI.centred(c.target[0], c.target[1], c.roi_size, self.camera.sensor)
        self._reset_offset_watch()  # each (re)acquisition starts the watch afresh
        self._set_state("guiding")
        guess: tuple[float, float] = (star.x, star.y)
        bad = 0
        last_t: float | None = None
        fine, cal = self.fine, self.fine_cal
        assert fine is not None
        while not self._stop.is_set():
            try:
                if self.offset is not None:
                    self._update_offset()  # proper motion, refraction, field rotation
                frame = await self.camera.expose(c.exposure, self._roi, c.gain)
                self.frames += 1
                m = self._centroider.measure(frame, guess)
                if not m.valid and c.wide_search:
                    m = self._search_window(frame, guess) or m
                why = self._check(m)
                if why is not None:
                    bad += 1
                    self._record(frame, m, None, math.nan, valid=False)
                    self._device_ok()  # the camera answered; nothing else was due
                    if bad >= c.lost_frames:
                        return why
                    continue
                bad = 0
                guess = (m.x, m.y)
                dt = frame.t_end - last_t if last_t is not None else c.exposure
                last_t = frame.t_end
                u = np.zeros(2)
                latency = processing = math.nan
                cal = self.fine_cal  # the mount's may be refreshed (field rotation)
                if c.mode == "closed" and cal is not None:
                    u = self.controller.update((m.x, m.y), dt)
                    d = cal.to_device(u)
                    res = await fine.move_by(float(d[0]), float(d[1]))
                    latency = res.t_sent - frame.t_end
                    if frame.t_ready is not None:
                        processing = res.t_sent - frame.t_ready
                    if res.at_limit:
                        clipped_pix = cal.to_pixels(res.clipped)
                        self.controller.saturated(
                            (np.sign(clipped_pix[0]), np.sign(clipped_pix[1]))
                        )
                        self.alarm("tiptilt_limit", f"{fine.name} at its range limit")
                    if self.offloader is not None and fine is self.tiptilt:
                        self.offloader.record()
                        await self.offloader.maybe_offload()
                self._record(frame, m, u, latency, processing=processing)
                self._check_alarms()
                self._publish()
                # Only a whole step (frame and move) ends an outage: a camera
                # that answers must not hide a mount that does not.
                self._device_ok()
            except Exception as exc:
                # A camera, tip/tilt or mount that stops answering for a
                # moment (GuideConfig.device_grace): try the frame again.
                if await self._ride_through(exc):
                    last_t = None  # no controller step across the outage
                    continue
                raise
        return None

    def _search_window(self, frame: Frame, guess: tuple[float, float]) -> Measurement | None:
        """The guide star anywhere in the frame (GuideConfig.wide_search),
        the candidate nearest ``guess`` first; None if there is none."""
        c = self.config
        ref = self._ref_flux
        if ref is None or ref <= 0:
            return None
        try:
            data = np.asarray(frame.data)
            bkg, _ = background_and_noise(data.astype(float, copy=False))
            cands = find_stars(data, nsigma=5.0, max_stars=SELECT_STARS)
            gx, gy = guess[0] - frame.roi.x, guess[1] - frame.roi.y
            cands.sort(key=lambda s: (s[0] - gx) ** 2 + (s[1] - gy) ** 2)
            lo, hi = c.lost_flux_fraction * ref, ref / c.lost_flux_fraction
            for x, y, _ in cands:
                if _hot_pixel(data, int(x), int(y), bkg, c.hot_pixel_fraction):
                    continue
                m = self._centroider.measure(frame, (x + frame.roi.x, y + frame.roi.y))
                if m.valid and lo <= m.flux <= hi:
                    log.info(
                        "%s: guide star found %.1f px from its last position",
                        c.scope,
                        math.hypot(m.x - guess[0], m.y - guess[1]),
                    )
                    self.wide_finds += 1
                    return m
        except Exception as exc:  # the search must never stop guiding
            log.warning("guide window search: %s", exc)
        return None

    def _check(self, m: Measurement) -> str | None:
        c = self.config
        if not m.valid:
            return m.reason or "no star"
        if self._roi is not None and not self._roi.contains(m.x, m.y, margin=2):
            return "the star left the guide window"
        if self._ref_flux is not None and m.flux < c.lost_flux_fraction * self._ref_flux:
            return f"flux {m.flux:.0f} < {c.lost_flux_fraction} x reference {self._ref_flux:.0f}"
        # Reference flux: a slow running mean of good frames.
        self._ref_flux = m.flux if self._ref_flux is None else 0.98 * self._ref_flux + 0.02 * m.flux
        return None

    def _record(
        self,
        frame: Frame,
        m: Measurement,
        u: np.ndarray | None,
        latency: float,
        valid: bool = True,
        processing: float = math.nan,
    ) -> None:
        self.last = m
        tgt = self.config.target or (math.nan, math.nan)
        pos = self.fine.position if self.fine is not None else (math.nan, math.nan)
        u = u if u is not None else np.zeros(2)
        counts = math.nan
        fib = self.fiber or self.config.target
        if self.config.fiber_flux and fib is not None:
            r = self.config.fiber_aperture or self.config.fiber_radius
            got = fiber_counts(frame, fib[0], fib[1], r, self.config.fiber_annulus)
            if got is not None:
                counts = got
                self.flux_frames.append((frame.t_start, frame.t_end, max(0.0, got)))
        if self.config.guide_log:
            fx, fy = fib if fib is not None else (math.nan, math.nan)
            self.log_frames.append(
                GuideLogRow(
                    frame.t_start,
                    frame.t_end,
                    valid,
                    m.x,
                    m.y,
                    tgt[0],
                    tgt[1],
                    float(fx),
                    float(fy),
                    m.flux,
                    m.fwhm,
                    counts,
                )
            )
        if self.config.guide_stamps:
            self._stamp(frame, m, u, tgt, fib, counts, valid)
        if valid:
            self._watch_offset(frame.t_end, m.x - tgt[0], m.y - tgt[1])
        self.records.append(
            FrameRecord(
                frame.t_end,
                m.x,
                m.y,
                m.flux,
                m.fwhm,
                m.x - tgt[0],
                m.y - tgt[1],
                float(u[0]),
                float(u[1]),
                float(pos[0]),
                float(pos[1]),
                latency,
                valid,
                processing,
                counts,
            )
        )

    def _stamp(
        self,
        frame: Frame,
        m: Measurement,
        u: np.ndarray,
        tgt: tuple[float, float],
        fib: tuple[float, float] | None,
        counts: float,
        valid: bool,
    ) -> None:
        """Queue this frame's stamp around the fiber (robofast.guider.guide_stamps)."""
        from robofast.guider.guide_stamps import StampRecord, cut_stamp

        try:
            fx, fy = (float(fib[0]), float(fib[1])) if fib is not None else (math.nan, math.nan)
            data = np.asarray(frame.data)
            ny, nx = data.shape
            cx, cy = (fx, fy) if math.isfinite(fx) else (float(tgt[0]), float(tgt[1]))
            cut, x0, y0 = cut_stamp(data, frame.roi.x, frame.roi.y, cx, cy, self.config.stamp_size)
            self.stamp_frames.append(
                StampRecord(
                    cut, x0, y0, (frame.roi.x, frame.roi.y, nx, ny),
                    frame.t_start, frame.t_end, frame.exposure, frame.index, valid,
                    m.x, m.y, float(tgt[0]), float(tgt[1]), fx, fy,
                    float(self.config.fiber_aperture or self.config.fiber_radius),
                    m.flux, m.fwhm, counts, float(u[0]), float(u[1]), frame.gain,
                )
            )  # fmt: skip
        except Exception as exc:  # a stamp must never stop guiding
            log.warning("guide stamp: %s", exc)

    def _reset_offset_watch(self) -> None:
        self._offsets.clear()
        self.offset_arcsec = math.nan
        self._offset_high_since = None

    def _watch_offset(self, t: float, ex: float, ey: float) -> None:
        """The ``offset_high`` watch (GuideConfig.offset_alarm): the mean
        offset over the last ``offset_alarm_window`` seconds of valid
        guide frames, alarmed once it has stayed above the threshold for
        ``offset_alarm_time`` seconds."""
        c = self.config
        if not (math.isfinite(ex) and math.isfinite(ey)):
            return
        q = self._offsets
        q.append((t, ex, ey))
        while q and t - q[0][0] > c.offset_alarm_window:
            q.popleft()
        if not c.plate_scale:
            return
        mx = sum(e[1] for e in q) / len(q)
        my = sum(e[2] for e in q) / len(q)
        self.offset_arcsec = math.hypot(mx, my) * c.plate_scale
        if c.offset_alarm is None or self.offset_arcsec <= c.offset_alarm:
            self._offset_high_since = None
            return
        if self._offset_high_since is None:
            self._offset_high_since = t
        if t - self._offset_high_since >= c.offset_alarm_time:
            self.alarm(
                "offset_high",
                f"star {self.offset_arcsec:.2f} arcsec from the setpoint"
                f" for {t - self._offset_high_since:.0f} s (alarm at {c.offset_alarm} arcsec)",
                offset_arcsec=round(self.offset_arcsec, 3),
                offset_pixels=[round(mx, 3), round(my, 3)],
            )

    # -- telemetry --------------------------------------------------------------------

    def summary(self) -> dict[str, Any]:
        recs = [r for r in self.records if r.valid]
        out: dict[str, Any] = {"frames": self.frames, "window": len(self.records)}
        if not recs:
            return out
        ex = np.array([r.ex for r in recs])
        ey = np.array([r.ey for r in recs])
        rms = float(np.sqrt(np.mean(ex**2 + ey**2)))
        lat = [r.latency for r in recs if math.isfinite(r.latency)]
        ts = [r.t for r in self.records]
        rate = (len(ts) - 1) / (ts[-1] - ts[0]) if len(ts) > 1 and ts[-1] > ts[0] else 0.0
        last = recs[-1]
        out.update(
            residual_rms=rms,
            residual_x=float(np.sqrt(np.mean(ex**2))),
            residual_y=float(np.sqrt(np.mean(ey**2))),
            x=last.x,
            y=last.y,
            flux=float(np.mean([r.flux for r in recs])),
            fwhm=_nanmean([r.fwhm for r in recs]),
            correction=[last.ux, last.uy],
            position=[last.tt_a, last.tt_b],
            loop_rate=rate,
            valid_fraction=len(recs) / len(self.records),
        )
        if lat:
            lat_sorted = sorted(lat)
            out.update(
                latency_median=statistics.median(lat),
                latency_p95=lat_sorted[min(len(lat) - 1, int(0.95 * len(lat)))],
                latency_max=lat_sorted[-1],
            )
        proc = sorted(r.processing for r in recs if math.isfinite(r.processing))
        if proc:
            out.update(
                processing_median=statistics.median(proc),
                processing_p95=proc[min(len(proc) - 1, int(0.95 * len(proc)))],
            )
        if self.fine is not None:
            out["range_fraction"] = range_fraction(self.fine)
        ps = self.config.plate_scale
        if ps:
            out["residual_rms_arcsec"] = rms * ps
            if math.isfinite(self.offset_arcsec):
                out["offset_arcsec"] = self.offset_arcsec
            if self.last is not None and math.isfinite(self.last.fwhm):
                out["fwhm_arcsec"] = out["fwhm"] * ps
            # The live seeing (docs/seeing.md): a whole star's FWHM; on the
            # fiber (annulus) the width learned from a star clear of the
            # hole, never the fit of the spill around it.
            if getattr(self._centroider, "name", "") == "annulus":
                px = getattr(self._centroider, "seeing", None)
            else:
                px = out["fwhm"]
            if px is not None and math.isfinite(px) and px > 0:
                out["seeing_arcsec"] = px * ps
        return out

    def _check_alarms(self) -> None:
        c = self.config
        if len(self.records) < (self.records.maxlen or 20) // 2:
            return
        s = self.summary()
        if s.get("residual_rms", 0.0) > c.residual_alarm:
            self.alarm("residual_high", f"residual rms {s['residual_rms']:.2f} px")
        if s.get("range_fraction", 0.0) >= c.limit_alarm:
            self.alarm("tiptilt_limit", f"{self.fine.name if self.fine else '?'} near its limit")

    def status(self) -> dict[str, Any]:
        c = self.config
        return {
            "state": self.state,
            "reason": self.reason,
            "progress": self.progress,
            "rotation": self.rotation_status(),
            "acquisition": None if self.acquirer is None else self.acquirer.summary(),
            "mode": c.mode,
            "target": list(c.target) if c.target else None,
            "guide_mode": "offset" if self.offset is not None else "target",
            "fiber": list(self.fiber) if self.fiber else (list(c.target) if c.target else None),
            "fiber_nominal": list(self.fiber_nominal) if self.fiber_nominal else None,
            "fiber_offset": list(c.fiber_offset),
            "plate_scale": c.plate_scale,
            "offset_guide": None
            if self.offset is None
            else {**self.offset.describe(), "now": self.offset_info},
            "roi": self._roi.as_json() if self._roi else None,
            "roi_size": c.roi_size,
            "exposure": c.exposure,
            "centroider": getattr(self._centroider, "name", "?"),
            "controller": self.controller.state(),
            "fine": None if self.fine is None else self.fine.name,
            "tiptilt": None
            if self.tiptilt is None
            else {
                "name": self.tiptilt.name,
                "units": self.tiptilt.units,
                "position": list(self.tiptilt.position),
                "centre": list(self.tiptilt.centre),
                "range_fraction": range_fraction(self.tiptilt),
            },
            "mount": None
            if self.mount is None
            else {"name": self.mount.name, "offset_total": list(self.mount.position)},
            "offloads": 0 if self.offloader is None else self.offloader.count,
            "reacquisitions": self.reacquisitions,
            "wide_finds": self.wide_finds,
            "acquisition_sample": self.acq_sample,
            "telemetry": self.summary(),
            "alarms": [asdict(a) for a in self.alarms],
        }

    def status_offset(self) -> dict[str, Any] | None:
        """The guide mode and star for the FITS headers (:func:`publish_values`)."""
        if self.offset is None:
            return {"guide_mode": "target"}
        return {"guide_mode": "offset", **self.offset.describe(), "now": self.offset_info}

    def _publish(self, force: bool = False) -> None:
        now = self.clock.now()
        if not force and now - self._last_publish < self.config.publish_interval:
            return
        self._last_publish = now
        s = self.summary()
        if self.registry is not None:
            try:
                publish_values(
                    self.registry,
                    self.config.scope,
                    self.state,
                    s,
                    target=self.fiber or self.config.target,
                    exposure=self.config.exposure,
                    tiptilt_position=None if self.tiptilt is None else self.tiptilt.position,
                    offset=self.status_offset(),
                )
            except Exception:
                log.exception("guider: publishing values")
        if self.publisher is not None and self.records and self.state == "guiding":
            try:
                self.publisher.publish(self, s)
            except Exception as exc:
                log.warning("guider: redis publish failed: %r", exc)


def _nanmean(v: list[float]) -> float:
    vals = [x for x in v if math.isfinite(x)]
    return float(np.mean(vals)) if vals else math.nan


#: Registry names (``<scope>.<name>``), FITS keyword, unit, comment.
VALUES: dict[str, tuple[str, str, str]] = {
    "guide_state": ("GUIDSTAT", "", "Guider state"),
    "guide_rms": ("GUIDRMS", "pix", "Guide residual rms (pixels)"),
    "guide_rms_arcsec": ("GUIDRMSA", "arcsec", "Guide residual rms (arcsec)"),
    "guide_flux": ("GUIDFLUX", "adu", "Guide star flux per frame (ADU)"),
    "guide_fwhm": ("GUIDFWHM", "pix", "Guide star FWHM (pixels)"),
    "guide_seeing": ("GUIDSEE", "arcsec", "Seeing FWHM from the guide camera"),
    "guide_rate": ("GUIDRATE", "Hz", "Guide loop rate"),
    "guide_latency": ("GUIDLAT", "s", "Guide latency, exposure end to command (median)"),
    "guide_exptime": ("GUIDEXP", "s", "Guide exposure time"),
    "guide_offset_arcsec": ("GUIDOFFA", "arcsec", "Mean guide star offset from its setpoint"),
    "fiber_x": ("XSCIFIB", "pix", "X pixel of the science fiber (guide camera)"),
    "fiber_y": ("YSCIFIB", "pix", "Y pixel of the science fiber (guide camera)"),
    "tiptilt_a": ("TTPOSA", "", "Tip/tilt position, axis A"),
    "tiptilt_b": ("TTPOSB", "", "Tip/tilt position, axis B"),
    "guide_mode": ("GUIDMODE", "", "Guided on: target (annulus) or offset star"),
    "gstar_source": ("GSSOURCE", "", "Offset guide star: offset, coordinates, catalog"),
    "gstar_ra": ("GSRA", "deg", "Offset guide star RA (ICRS, epoch of obs)"),
    "gstar_dec": ("GSDEC", "deg", "Offset guide star Dec (ICRS, epoch of obs)"),
    "gstar_g": ("GSMAG", "mag", "Offset guide star magnitude (Gaia G)"),
    "gstar_id": ("GSID", "", "Offset guide star catalog source_id"),
    "gstar_east": ("GSOFFE", "arcsec", "Guide star minus target, east"),
    "gstar_north": ("GSOFFN", "arcsec", "Guide star minus target, north"),
    "gstar_x": ("GSPIXX", "pix", "Guide star setpoint X (guide camera)"),
    "gstar_y": ("GSPIXY", "pix", "Guide star setpoint Y (guide camera)"),
    "gstar_dar": ("GSDAR", "arcsec", "Differential refraction across the offset"),
}


def publish_values(
    registry: Any,
    scope: str,
    state: str,
    summary: dict[str, Any],
    *,
    target: tuple[float, float] | list[float] | None,
    exposure: float | None,
    tiptilt_position: tuple[float, float] | list[float] | None,
    max_age: float = 10.0,
    measured: datetime | None = None,
    offset: dict[str, Any] | None = None,
) -> None:
    """Publish the guider's state to a value registry (design.md 3.8):
    ``<scope>.guide_*`` with FITS keywords (:data:`VALUES`). Used by the
    service for its own registry and by
    :class:`~robofast.guider.service.GuiderRemote` for the
    sequencer's."""
    vals: dict[str, Any] = {"guide_state": state}
    if exposure is not None:
        vals["guide_exptime"] = exposure
    if target is not None:
        vals["fiber_x"], vals["fiber_y"] = (round(float(v), 3) for v in target)
    if state == "guiding":
        for name, key in (
            ("guide_rms", "residual_rms"),
            ("guide_rms_arcsec", "residual_rms_arcsec"),
            ("guide_flux", "flux"),
            ("guide_fwhm", "fwhm"),
            ("guide_seeing", "seeing_arcsec"),
            ("guide_rate", "loop_rate"),
            ("guide_latency", "latency_median"),
            ("guide_offset_arcsec", "offset_arcsec"),
        ):
            v = summary.get(key)
            if isinstance(v, (int, float)) and math.isfinite(v):
                vals[name] = round(float(v), 6)
    if tiptilt_position is not None:
        vals["tiptilt_a"], vals["tiptilt_b"] = (round(float(p), 6) for p in tiptilt_position)
    if offset is not None:
        vals.update(_offset_values(offset))
    for name, value in vals.items():
        kw, unit, comment = VALUES[name]
        registry.publish(
            f"{scope}.{name}",
            value,
            max_age=max_age,
            measured=measured,
            unit=unit,
            keyword=kw,
            comment=comment,
        )


def _offset_values(offset: dict[str, Any]) -> dict[str, Any]:
    """The ``guide_mode`` and ``gstar_*`` values of a status's offset entry."""
    vals: dict[str, Any] = {"guide_mode": offset.get("guide_mode", "target")}
    if vals["guide_mode"] != "offset":
        return vals
    star = offset.get("star") or {}
    now = offset.get("now") or {}
    vals["gstar_source"] = star.get("source", "?")
    for name, key in (("gstar_ra", "ra"), ("gstar_dec", "dec"), ("gstar_g", "g")):
        if star.get(key) is not None:
            vals[name] = round(float(star[key]), 7)
    if star.get("source_id") is not None:
        vals["gstar_id"] = str(star["source_id"])
    for name, key in (("gstar_east", "east"), ("gstar_north", "north")):
        if now.get(key) is not None:
            vals[name] = round(float(now[key]), 3)
    sp = now.get("setpoint")
    if sp:
        vals["gstar_x"], vals["gstar_y"] = (round(float(v), 3) for v in sp)
    dar = now.get("refraction")
    if dar:
        vals["gstar_dar"] = round(math.hypot(float(dar[0]), float(dar[1])), 4)
    return vals
