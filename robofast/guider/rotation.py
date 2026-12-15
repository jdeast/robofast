"""The sky PA, double-checked by every acquisition (docs/guider.md, "Rotation").

The angle between the guide camera and the sky (MINERVA: the live sky PA,
``parang + rotator_offset - rotator``, robofast.guider.skypa) is a
**constant** of the port. It legitimately changes only after site work on
the FAU or when the rotator loses its position; anything else is a fault
to surface (a wrong measurement, a wrong formula), never something to
absorb silently (JDE 2026-12-11).

Every coarse acquisition move measures it for free: the move should have
taken the star by the offset it was given (``p`` pixels) and took it by
``q``. The ratio ``q/p`` (pixel space, as a complex number: rotation and
scale, so a mirrored field's parity does not matter) is the calibration's
error.

**Noise and the shake gate** (JDE 2026-12-15: T4's 25 px wind shake read
as a ~65 deg rotator error). The star's position on any one frame is off
by ``noise`` pixels (rms, both axes together): seeing, and wind shake,
which can be ten times the seeing. ``q`` is the difference of two such
positions, so its component across ``p`` is off by ``noise`` pixels too,
and one move measures the angle to ``sigma ~ noise / |p|`` radians. The
noise is the largest of:

* ``rotation_jitter_px``, the floor (seeing on a still night);
* the star's scatter on the guide frames of the last
  ``rotation_noise_age`` seconds (a reacquisition after a lost star, or the
  previous target's guiding), or, when there are none and a significant
  rotation is claimed, on ``rotation_noise_frames`` repeated acquisition
  frames taken before acting on it (the loop measures; :meth:`set_noise`);
* the moves' own fit residual, once there are three (four degrees of
  freedom).

A move shorter than ``rotation_noise_ratio`` times the noise (5: 1/5 rad,
+-11.5 deg a move) is **excluded**: logged and kept in the record, but it
counts toward nothing (no ``skypa_mismatch``, no ``rotator_drift``, no
rescue). An acquisition whose moves are all excluded is recorded with
``excluded`` set and leaves the evidence run as it was. The estimate
weights the remaining moves by ``|p|**2``; its uncertainty is the larger
of ``noise / sqrt(sum |p|**2)`` and the moves' scatter.

What is done with it, in order:

1. **Always**: logged, kept in the record (status, the service's JSON), and
   checked against the configured angle: a significant disagreement (over
   ``rotation_alarm`` degrees and ``rotation_sigmas`` sigma) on one
   acquisition is a ``skypa_mismatch`` alarm at once. It is **not**
   applied.
2. **Rescue**: an acquisition visibly failing (a move that passed the gate
   left more than ``rotation_rescue_ratio`` of the distance, or went the
   wrong way) with a significant measured rotation uses the measured
   correction for the rest of that acquisition and its guiding
   only (alarm ``rotation_rescue``). The next acquisition starts from the
   configured angle again.
3. **Evidence**: ``rotation_evidence_n`` acquisitions in a row each
   significant and agreeing raise ``rotator_drift`` and set
   ``evidence`` (the sequencer's ``rotator_home``: park, home the rotator,
   once a night).
4. **After a home** (:meth:`RotationMonitor.homed`): the next estimate
   must be back near the configured angle. If it is not, the FAU moved or
   the formula is wrong: alarm ``skypa_offset_changed`` and an
   operator-visible **override** (the measured angle, applied from then on,
   shown in the status and kept with its date), never written into the
   configuration.

Legacy's ``cdk700.calibrateRotator`` measured the same thing on purpose (a
jog in RA, the star's motion, ``rotatoroffset[port] = skypa - parang +
rotpos``, in memory only); this is its automatic, every-acquisition form.
"""

from __future__ import annotations

import cmath
import math
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

__all__ = ["RotationMonitor"]

#: Records kept (status and the service's file).
RECORDS = 50


def _deg(z: complex) -> float:
    return math.degrees(cmath.phase(z))


def _unit(theta_deg: float) -> complex:
    return cmath.rect(1.0, math.radians(theta_deg))


def _fit(steps: list[tuple[complex, float]]) -> tuple[complex, float, float]:
    """The moves' common correction, weighted by ``|p|**2``: (rotation and
    scale as one complex number, the angle in degrees, the scale)."""
    w = [m * m for _, m in steps]
    z = sum(wi * t / abs(t) for wi, (t, _) in zip(w, steps, strict=True))
    theta = _deg(z)
    scale = sum(wi * abs(t) for wi, (t, _) in zip(w, steps, strict=True)) / sum(w)
    return cmath.rect(scale, math.radians(theta)), theta, scale


class RotationMonitor:
    """One guider's sky-PA check (module doc). ``config`` is the guider's
    :class:`~robofast.guider.loop.GuideConfig`; ``alarm(kind, message,
    **extra)`` raises an alarm; ``changed()`` is called after every record
    or override change (the service persists them)."""

    def __init__(
        self,
        config: Any,
        alarm: Callable[..., None],
        *,
        now_utc: Callable[[], str] | None = None,
    ) -> None:
        self.config = config
        self._alarm = alarm
        self.now_utc = now_utc or (lambda: datetime.now(UTC).isoformat(timespec="seconds"))
        self.changed: Callable[[], None] | None = None
        #: This acquisition's moves of a plausible scale: (correction vs the
        #: base, |p|); the shake gate picks the ones used (module doc).
        self._steps: list[tuple[complex, float]] = []
        self._rejected = 0
        #: This acquisition's measured position noise (px rms, both axes;
        #: None: unmeasured) and where it came from.
        self._noise: float | None = None
        self._noise_source = ""
        #: Applied within this acquisition and its guiding only.
        self.rescue: complex = 1 + 0j
        #: Operator-visible override (after skypa_offset_changed): rotation
        #: applied on top of the configured calibration, and its record.
        self.override: complex = 1 + 0j
        self.override_info: dict[str, Any] | None = None
        self.records: deque[dict[str, Any]] = deque(maxlen=RECORDS)
        #: Significant estimates in a row since the last home/reset.
        self._run: list[dict[str, Any]] = []
        self.evidence: dict[str, Any] | None = None
        self.verify_pending = False
        self.verified_utc: str | None = None
        #: The latest acquisition's record (None: it measured nothing).
        self.current: dict[str, Any] | None = None

    # -- what the loop applies ---------------------------------------------------

    def correction(self) -> complex:
        """The rotation (and scale) applied to the mount calibration now."""
        return self.rescue * self.override

    @property
    def rescued(self) -> bool:
        return self.rescue != 1

    # -- one acquisition -----------------------------------------------------------

    def begin(self, noise_px: float | None = None, source: str = "guide frames") -> None:
        """A new acquisition; ``noise_px``: the star's recent position
        scatter (px rms, both axes), if known."""
        self._steps = []
        self._rejected = 0
        self.rescue = 1 + 0j
        self._noise = None
        self._noise_source = ""
        if noise_px is not None:
            self.set_noise(noise_px, source)

    def set_noise(self, noise_px: float, source: str) -> None:
        """The star's measured position scatter (px rms, both axes)."""
        if math.isfinite(noise_px):
            self._noise = float(noise_px)
            self._noise_source = source

    @property
    def noise_measured(self) -> bool:
        return self._noise is not None

    def noise(self) -> tuple[float, str]:
        """The position noise used now (px rms, both axes) and its source:
        the largest of the floor, the measured scatter and the moves' fit
        residual (module doc)."""
        best = (float(self.config.rotation_jitter_px), "floor")
        if self._noise is not None and self._noise > best[0]:
            best = (self._noise, self._noise_source)
        fit = self._fit_noise()
        if fit is not None and fit > best[0]:
            best = (fit, "move fit")
        return best

    def _fit_noise(self) -> float | None:
        """The position noise implied by the moves' scatter about their
        common rotation and scale (three moves or more)."""
        n = len(self._steps)
        if n < 3:
            return None
        z = _fit(self._steps)[0]
        # A move's displacement residual |p| |t - z| carries two positions'
        # noise (2 noise**2); the fit took 2 of the 2n degrees of freedom.
        ss = sum((m * abs(t - z)) ** 2 for t, m in self._steps)
        return math.sqrt(ss / (2 * (n - 1)))

    def passes(self, move_px: float) -> bool:
        """Whether a move of ``move_px`` pixels passes the shake gate now
        (module doc)."""
        return move_px >= self.config.rotation_noise_ratio * self.noise()[0]

    def _used(self) -> list[tuple[complex, float]]:
        """The moves that pass the shake gate."""
        return [s for s in self._steps if self.passes(s[1])]

    def step(self, predicted: complex, observed: complex) -> bool:
        """One coarse move: should have moved ``predicted`` pixels, moved
        ``observed``. Returns whether the move is used (a plausible scale
        and not shorter than the shake gate)."""
        c = self.config
        p, q = complex(predicted), complex(observed)
        if abs(p) < c.rotation_min_motion or abs(q) < c.rotation_min_motion:
            return False  # too small a move to say anything
        # Relative to the base (configured + override): what was applied
        # this move included the rescue.
        total = (q / p) * self.rescue
        lo, hi = c.rotation_scale_range
        if not lo <= abs(total) <= hi:
            self._rejected += 1
            return False  # probably another star after the move
        self._steps.append((total, abs(p)))
        return self.passes(abs(p))

    def _describe(self, steps: list[tuple[complex, float]]) -> dict[str, Any]:
        noise, source = self.noise()
        _, theta, scale = _fit(steps)
        w = [m * m for _, m in steps]
        formal = math.degrees(noise / math.sqrt(sum(w)))
        scatter = 0.0
        if len(steps) >= 2:
            d = [_deg(t / _unit(theta)) for t, _ in steps]
            var = sum(wi * di * di for wi, di in zip(w, d, strict=True)) / sum(w)
            scatter = math.sqrt(var / (len(d) - 1))
        return {
            "theta_deg": round(theta, 2),
            "sigma_deg": round(max(formal, scatter), 2),
            "scale": round(scale, 4),
            "moves": len(steps),
            "largest_move_px": round(max(m for _, m in steps), 1),
            "noise_px": round(noise, 2),
            "noise_source": source,
            "excluded_moves": sum(not self.passes(m) for _, m in self._steps),
        }

    def estimate(self) -> dict[str, Any] | None:
        """This acquisition's estimate so far (relative to the base), from
        the moves that pass the shake gate; None: none does."""
        used = self._used()
        return self._describe(used) if used else None

    def _significant(self, theta: float, sigma: float) -> bool:
        c = self.config
        return abs(theta) > c.rotation_alarm and abs(theta) > c.rotation_sigmas * sigma

    def needs_noise(self) -> bool:
        """Whether a significant rotation is claimed with no measured noise
        (the loop then measures it on repeated frames before acting)."""
        if self._noise is not None or self.config.rotation_noise_frames <= 0:
            return False
        est = self.estimate()
        return est is not None and self._significant(est["theta_deg"], est["sigma_deg"])

    def maybe_rescue(self, ratio: float, wrong_way: bool) -> dict[str, Any] | None:
        """The acquisition is visibly failing: apply this acquisition's
        estimate for the rest of it (and its guiding). Returns the estimate
        applied, or None."""
        c = self.config
        if not c.rotation_learn or not (wrong_way or ratio > c.rotation_rescue_ratio):
            return None
        est = self.estimate()
        if est is None or not self._significant(est["theta_deg"], est["sigma_deg"]):
            return None  # nothing measured past the shake: not the rotation
        z = cmath.rect(est["scale"], math.radians(est["theta_deg"]))
        if abs(self.rescue - z) < 1e-6:
            return None
        self.rescue = z
        self._alarm(
            "rotation_rescue",
            f"acquisition failing (a move left {ratio:.2f} of the distance): using the measured"
            f" rotation {est['theta_deg']:+.1f} +- {est['sigma_deg']:.1f} deg, scale"
            f" {est['scale']:.3f} for this acquisition only",
            **est,
        )
        return est

    def end(self, context: dict[str, Any]) -> dict[str, Any] | None:
        """The acquisition is over: record its estimate, check it against
        the configured angle (``skypa_mismatch``), the evidence rule
        (``rotator_drift``) and a pending post-home check
        (``skypa_offset_changed``). ``context``: scope, port, the live sky
        PA's terms (skypa, parang, rotator) where known. Returns the
        record (None: nothing measured)."""
        est = self.estimate()
        excluded = est is None
        if excluded and self._steps:
            # Every move shorter than the shake gate: kept for the record
            # (what the moves said, all of them), counted toward nothing.
            est = self._describe(self._steps)
        self._steps = []
        self.current = None
        if est is None:
            return None
        theta, sigma = est["theta_deg"], est["sigma_deg"]
        significant = not excluded and self._significant(theta, sigma)
        over = _deg(self.override) if self.override != 1 else 0.0
        rec: dict[str, Any] = {
            "utc": self.now_utc(),
            **{k: v for k, v in context.items() if v is not None},
            **est,
            # vs the configured angle (the override included)
            "theta_vs_config_deg": round(theta + over, 2),
            "override_deg": round(over, 2) if self.override != 1 else None,
            "significant": significant,
            "excluded": excluded,
            "rescued": self.rescued,
        }
        if "skypa" in context and context["skypa"] is not None:
            # A live sky PA: the pixel-space rotation is the sky PA's error.
            rec["skypa_config_deg"] = round(float(context["skypa"]), 2)
            rec["skypa_measured_deg"] = round((float(context["skypa"]) + theta + over) % 360.0, 2)
        self.records.append(rec)
        self.current = rec
        if significant:
            self._alarm(
                "skypa_mismatch",
                f"sky PA off by {theta:+.1f} +- {sigma:.1f} deg on this acquisition"
                f" ({context.get('scope')}, port {context.get('port')}, measured"
                f" {rec.get('skypa_measured_deg', '?')} vs configured"
                f" {rec.get('skypa_config_deg', '?')} deg, rotator {context.get('rotator', '?')})",
                **rec,
            )
        if excluded:
            pass  # shake: no evidence either way, and no verdict after a home
        elif self.verify_pending:
            self._verify(rec)
        else:
            self._evidence(rec)
        if self.changed is not None:
            self.changed()
        return rec

    # -- evidence and the home ---------------------------------------------------------

    def _evidence(self, rec: dict[str, Any]) -> None:
        c = self.config
        if not rec["significant"]:
            self._run = []
            self.evidence = None
            return
        self._run.append(rec)
        run = self._run[-c.rotation_evidence_n :]
        if len(run) < c.rotation_evidence_n:
            return
        thetas = [r["theta_deg"] for r in run]
        sig = [max(r["sigma_deg"], 0.1) for r in run]
        wts = [1 / s / s for s in sig]
        mean = sum(w * t for w, t in zip(wts, thetas, strict=True)) / sum(wts)
        err = 1 / math.sqrt(sum(wts))
        agree = all(
            abs(t - mean) <= max(c.rotation_alarm, c.rotation_sigmas * s)
            for t, s in zip(thetas, sig, strict=True)
        )
        if not agree or abs(mean) <= c.rotation_sigmas * err:
            return
        first = self.evidence is None
        self.evidence = {
            "theta_deg": round(mean, 2),
            "sigma_deg": round(err, 2),
            "acquisitions": len(run),
            "utc": rec["utc"],
        }
        if first:
            self._alarm(
                "rotator_drift",
                f"{len(run)} acquisitions in a row agree: the sky PA is off by {mean:+.1f} +-"
                f" {err:.1f} deg: the rotator may have lost its position (a rotator home is"
                " due, where robofast may run one)",
                **self.evidence,
            )

    def homed(self) -> None:
        """The rotator was homed: start afresh and check the next estimate."""
        self._run = []
        self.evidence = None
        self.rescue = 1 + 0j
        self.verify_pending = True
        if self.changed is not None:
            self.changed()

    def _verify(self, rec: dict[str, Any]) -> None:
        self.verify_pending = False
        if not rec["significant"]:
            self.verified_utc = rec["utc"]
            return
        # Still off after a home: not the rotator. Surface it; apply the
        # measured angle as an operator-visible override, never silently
        # into the configuration.
        self.override = self.override * _unit(rec["theta_deg"])
        self.override_info = {
            "theta_deg": round(_deg(self.override), 2),
            "since": rec["utc"],
            "reason": "still off after a rotator home",
        }
        self._run = []
        self.evidence = None
        self._alarm(
            "skypa_offset_changed",
            f"the sky PA is still off by {rec['theta_deg']:+.1f} +- {rec['sigma_deg']:.1f} deg"
            " after a rotator home: the FAU moved or the formula is wrong; recalibrate"
            " rotator_offset. Applying the measured angle as an override until then.",
            **self.override_info,
        )

    # -- operator and persistence ---------------------------------------------------

    def set_override(self, theta_deg: float | None, reason: str = "operator") -> None:
        if theta_deg is None:
            self.override, self.override_info = 1 + 0j, None
        else:
            self.override = _unit(theta_deg)
            self.override_info = {
                "theta_deg": round(theta_deg, 2),
                "since": self.now_utc(),
                "reason": reason,
            }
        self._run = []
        self.evidence = None
        if self.changed is not None:
            self.changed()

    def clear(self) -> None:
        """A newly measured calibration: nothing measured before applies."""
        self.rescue = 1 + 0j
        self._run = []
        self.evidence = None
        self.verify_pending = False
        self.set_override(None)

    def status(self) -> dict[str, Any]:
        c = self.config
        return {
            "last": self.current,
            "last_measured": self.records[-1] if self.records else None,
            "records": len(self.records),
            "evidence": self.evidence,
            "run": len(self._run),
            "rescue": None
            if not self.rescued
            else {"theta_deg": round(_deg(self.rescue), 2), "scale": round(abs(self.rescue), 4)},
            "override": self.override_info,
            "verify_pending": self.verify_pending,
            "verified_utc": self.verified_utc,
            "alarm_deg": c.rotation_alarm,
            "sigmas": c.rotation_sigmas,
            "evidence_n": c.rotation_evidence_n,
        }

    def as_json(self) -> dict[str, Any]:
        return {"records": list(self.records), "override": self.override_info}

    def load(self, d: dict[str, Any], *, max_age_days: float) -> None:
        for r in d.get("records") or []:
            self.records.append(r)
        ov = d.get("override")
        if ov:
            try:
                age = (datetime.now(UTC) - datetime.fromisoformat(ov["since"])).days
            except (KeyError, ValueError):
                return
            if age <= max_age_days:
                self.override = _unit(float(ov["theta_deg"]))
                self.override_info = dict(ov)
