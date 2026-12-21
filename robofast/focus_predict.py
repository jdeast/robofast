"""Predicting the FAU focus, and when a measurement can be skipped
(docs/autofocus.md, "Predicted FAU focus"; docs/guider.md).

The sequencer focuses the guide camera before every spectrum
(``fau_autofocus``): a few minutes every half hour. Between measurements
the focus follows the gravity term (sin(alt)) and the primary mirror's
temperature well enough that, on a good anchor, a prediction can stand in
for a measurement. :class:`FauFocusPredictor` keeps, per telescope:

* the **anchor**: the last *accepted* measured best focus tonight, the
  focus-model values when it was measured (:class:`~robofast.autofocus.FocusModel`),
  its M3 port, when it was measured, and where the focuser was left;
* how many measurements in a row were skipped (or, in shadow, would
  have been), and whether the last run failed.

:meth:`FauFocusPredictor.decide` returns a :class:`FocusDecision`: the
prediction, its uncertainty

    sigma = sqrt(s0^2 + (a dt_h)^2 + (b |d sin alt|)^2 + (c |d M1|)^2)

(each difference from the anchor; infinite when a value it needs is not
valid at both ends), and the reasons a measurement is forced (an empty
list: it could be skipped). Values pass the
:class:`~robofast.autofocus.ValueGuards` first.

:class:`FocusDriftMonitor` watches the guide star's size while guiding and
reports when it grows past its night's baseline (log only).

Times are monotonic seconds (the virtual clock in the tests).
"""

from __future__ import annotations

import copy
import math
import statistics
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from robofast.autofocus import FOCUS_CONTEXT, FocusModel, ValueGuards, term_source, term_value

__all__ = [
    "M1_TERM",
    "POLICIES",
    "SINALT_TERM",
    "FauAnchor",
    "FauFocusPredictor",
    "FocusDecision",
    "FocusDriftMonitor",
    "SigmaModel",
]

#: The FAU focus policies (SequencerConfig.fau_autofocus_policy).
POLICIES = ("always", "predict")
#: The gravity term and the primary mirror's temperature (registry names,
#: ``{tel}`` the telescope).
SINALT_TERM = "sin:{tel}.tel.alt"
M1_TERM = "{tel}.ota.m1_temp"


@dataclass
class SigmaModel:
    """The prediction's 1-sigma error (focuser units: um at 1 um/step):
    ``s0`` at the anchor, growing ``per_hour`` with its age, ``per_sinalt``
    per unit of sin(alt) and ``per_m1`` per C of the primary mirror."""

    s0: float = 100.0
    per_hour: float = 49.0
    per_sinalt: float = 188.0
    per_m1: float = 0.0

    def sigma(self, dt_h: float, d_sinalt: float | None, d_m1: float | None) -> float:
        """Infinite when a difference it needs (nonzero coefficient) is None."""
        parts = [self.s0, self.per_hour * max(dt_h, 0.0)]
        for coeff, d in ((self.per_sinalt, d_sinalt), (self.per_m1, d_m1)):
            if coeff == 0:
                continue
            if d is None:
                return math.inf
            parts.append(coeff * abs(d))
        return math.sqrt(sum(p * p for p in parts))


@dataclass
class FauAnchor:
    """The last accepted FAU measurement of a telescope tonight."""

    focus: float
    values: dict[str, float]
    port: str | None
    time: float
    #: Where the focuser was left (best focus plus the fiber offset).
    focuser_left: float | None


@dataclass
class FocusDecision:
    telescope: str
    would_skip: bool
    reasons: list[str]
    predicted: float | None
    sigma: float
    inputs: dict[str, Any] = field(default_factory=dict)

    def event(self) -> dict[str, Any]:
        return {
            "telescope": self.telescope,
            "would_skip": self.would_skip,
            "reasons": list(self.reasons),
            "predicted": None if self.predicted is None else round(self.predicted, 1),
            "sigma": _num(self.sigma),
            "inputs": self.inputs,
        }


def _num(x: float | None, nd: int = 1) -> float | str | None:
    if x is None:
        return None
    return round(x, nd) if math.isfinite(x) else "inf"


@dataclass
class _TelState:
    model: FocusModel
    anchor: FauAnchor | None = None
    last_failed: bool = False
    skips: int = 0
    last_decision: float | None = None
    #: Where a skip left the focuser (its prediction plus the offset).
    focuser_left: float | None = None


class FauFocusPredictor:
    """Per-telescope anchors and the skip decision (module doc). ``models``:
    each telescope's :class:`FocusModel` terms (no terms: the prediction is
    the anchor). The other arguments are the SequencerConfig's
    ``fau_autofocus_*`` settings."""

    def __init__(
        self,
        *,
        models: dict[str, FocusModel] | None = None,
        sigma: SigmaModel | None = None,
        guards: ValueGuards | None = None,
        max_sigma: float = 150.0,
        max_anchor_age: float = 5400.0,
        max_idle: float = 3600.0,
        focuser_tolerance: float = 50.0,
        max_consecutive_skips: int = 2,
    ) -> None:
        self.models = dict(models or {})
        self.sigma_model = sigma or SigmaModel()
        self.guards = guards or ValueGuards()
        self.max_sigma = max_sigma
        self.max_anchor_age = max_anchor_age
        self.max_idle = max_idle
        self.focuser_tolerance = focuser_tolerance
        self.max_consecutive_skips = max_consecutive_skips
        self._tel: dict[str, _TelState] = {}

    def state(self, telescope: str) -> _TelState:
        st = self._tel.get(telescope)
        if st is None:
            model = copy.deepcopy(self.models.get(telescope) or FocusModel())
            st = self._tel[telescope] = _TelState(model)
        return st

    def names(self, telescope: str) -> list[str]:
        """The term names whose values the prediction reads."""
        st = self.state(telescope)
        return sorted({*st.model.terms, *FOCUS_CONTEXT, SINALT_TERM, M1_TERM})

    def clean(
        self, telescope: str, raw: dict[str, Any], now: float
    ) -> tuple[dict[str, float | None], dict[str, str]]:
        """Guarded values (term name -> value or None) and why some failed."""
        sources = {n: term_source(n).replace("{tel}", telescope) for n in raw}
        return self.guards.clean(raw, now, sources)

    def decide(
        self,
        telescope: str,
        port: str | None,
        values: dict[str, float | None],
        focuser_now: float | None,
        now: float,
        invalid: dict[str, str] | None = None,
    ) -> FocusDecision:
        """The prediction and whether it may stand in for a measurement.
        ``values``: guarded (:meth:`clean`). Counts the decision: a skip
        (would-be, in shadow) adds to the run of skips, a forced measurement
        ends it."""
        st = self.state(telescope)
        a = st.anchor
        reasons: list[str] = []
        inputs: dict[str, Any] = {
            "port": port,
            "values": {k: _num(v, 4) for k, v in values.items()},
            "focuser_now": _num(focuser_now),
            "skips": st.skips,
        }
        if invalid:
            inputs["invalid"] = dict(invalid)
        predicted: float | None = None
        sigma = math.inf
        if a is None:
            reasons.append("no_anchor")
        else:
            st.model.anchor, st.model.anchor_values = a.focus, a.values
            how = st.model.explain(values)
            predicted = how["predicted"]
            dt_h = (now - a.time) / 3600.0

            def delta(term: str) -> float | None:
                v, w = term_value(term, values.get(term)), a.values.get(term)
                return None if v is None or w is None else v - w

            d_sin, d_m1 = delta(SINALT_TERM), delta(M1_TERM)
            sigma = self.sigma_model.sigma(dt_h, d_sin, d_m1)
            left = st.focuser_left if st.focuser_left is not None else a.focuser_left
            inputs.update(
                anchor={
                    "focus": round(a.focus, 1),
                    "port": a.port,
                    "age_h": round(dt_h, 3),
                    "values": {k: round(v, 4) for k, v in a.values.items()},
                },
                d_sinalt=_num(d_sin, 4),
                d_m1=_num(d_m1, 3),
                terms_used=how["used"],
                terms_missing=how["missing"],
                focuser_left=_num(left),
            )
            if a.port != port:
                reasons.append("port_changed")
            if focuser_now is None:
                reasons.append("focuser_unread")
            elif left is not None and abs(focuser_now - left) > self.focuser_tolerance:
                reasons.append("focuser_moved")
            if now - a.time > self.max_anchor_age:
                reasons.append("anchor_too_old")
        if st.last_failed:
            reasons.append("last_failed")
        if st.last_decision is not None and now - st.last_decision > self.max_idle:
            reasons.append("idle")
        if st.skips >= self.max_consecutive_skips:
            reasons.append("max_consecutive_skips")
        if a is not None and not (sigma <= self.max_sigma):
            reasons.append("sigma")
        if predicted is None and a is not None:
            reasons.append("no_prediction")
        st.last_decision = now
        would_skip = not reasons
        st.skips = st.skips + 1 if would_skip else 0
        return FocusDecision(telescope, would_skip, reasons, predicted, sigma, inputs)

    def measured(
        self,
        telescope: str,
        port: str | None,
        result: dict[str, Any],
        values: dict[str, float | None],
        now: float,
    ) -> bool:
        """A measurement's result (the guider's): re-anchor on an accepted
        one (success, a finite focus, and not ``accepted: false``); a failed
        or rejected one forces the next measurement. True if re-anchored."""
        st = self.state(telescope)
        focus = result.get("focus")
        ok = (
            bool(result.get("success"))
            and result.get("accepted", True) is not False
            and isinstance(focus, int | float)
            and math.isfinite(float(focus))
        )
        st.skips = 0
        if not ok:
            st.last_failed = True
            return False
        st.last_failed = False
        anchor_values = {}
        for name, raw in values.items():
            v = term_value(name, raw)
            if v is not None:
                anchor_values[name] = v
        pos = result.get("focuser_position")
        left = float(pos) if isinstance(pos, int | float) else float(focus)  # type: ignore[arg-type]
        st.anchor = FauAnchor(float(focus), anchor_values, port, now, left)  # type: ignore[arg-type]
        st.focuser_left = None
        return True

    def skipped(self, telescope: str, focuser_left: float | None) -> None:
        """A skip moved the focuser to the prediction (never re-anchors)."""
        st = self.state(telescope)
        if focuser_left is not None:
            st.focuser_left = float(focuser_left)


class FocusDriftMonitor:
    """The guide star's size against its night's baseline (log only).

    :meth:`sample` takes the guider's FWHM (``{tel}.guide_fwhm``, px) while
    guiding. The baseline is a running low percentile (``percentile``) of
    every sample tonight; ``recent`` the median over the last ``window`` s.
    When recent exceeds ``ratio`` x baseline (and at least ``min_samples``
    are in the window and in the night), it returns the event's detail, at
    most once per ``interval`` s per telescope; else None.
    """

    def __init__(
        self,
        *,
        ratio: float = 1.3,
        window: float = 300.0,
        percentile: float = 10.0,
        interval: float = 900.0,
        min_samples: int = 10,
        max_history: int = 20000,
    ) -> None:
        self.ratio = ratio
        self.window = window
        self.percentile = percentile
        self.interval = interval
        self.min_samples = min_samples
        self._all: dict[str, deque[float]] = {}
        self._recent: dict[str, deque[tuple[float, float]]] = {}
        self._last_alarm: dict[str, float] = {}
        self._max_history = max_history

    def baseline(self, telescope: str) -> float | None:
        xs = self._all.get(telescope)
        if not xs or len(xs) < self.min_samples:
            return None
        s = sorted(xs)
        k = min(len(s) - 1, max(0, round(self.percentile / 100.0 * (len(s) - 1))))
        return s[k]

    def sample(self, telescope: str, fwhm: Any, now: float) -> dict[str, Any] | None:
        try:
            v = float(fwhm)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(v) or v <= 0:
            return None
        allv = self._all.setdefault(telescope, deque(maxlen=self._max_history))
        allv.append(v)
        rec = self._recent.setdefault(telescope, deque())
        rec.append((now, v))
        while rec and now - rec[0][0] > self.window:
            rec.popleft()
        base = self.baseline(telescope)
        if base is None or len(rec) < self.min_samples:
            return None
        recent = statistics.median(x for _, x in rec)
        if recent <= base * self.ratio:
            return None
        last = self._last_alarm.get(telescope)
        if last is not None and now - last < self.interval:
            return None
        self._last_alarm[telescope] = now
        return {
            "telescope": telescope,
            "baseline": round(base, 3),
            "recent": round(recent, 3),
            "ratio": round(recent / base, 3),
        }
