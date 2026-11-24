"""Weather limits: per-source staleness, hysteresis, rain, and the combined verdict.

Each evaluation judges every source afresh against ``now`` (never against a
time frozen at startup):

* **Staleness** is the reading's own measurement time vs ``now``. A stale,
  missing or failed source is *unknown*; its old values are not checked
  (and not served to Alpaca clients). A field with its own measurement time
  (``Reading.field_times``) goes stale on its own: it becomes missing, and a
  limited field that is missing makes the source unknown.
* **Limits** are ``[low, high]`` (inclusive; ``null`` = open-ended) per
  field, with a stricter ``open`` pair and a looser ``close`` pair.
  **Hysteresis** uses the bridge's own previous verdict: while it last said
  "safe" the close limits apply; otherwise (including at startup) the open
  limits do. The supervisor only opens while the bridge says safe, so
  "bridge safe" is the fail-safe stand-in for "enclosure open" and needs no
  extra input (see ``docs/weather_bridge.md``).
* A **group** of fields (e.g. several cloud sensors) is decided by the first
  one in its list with a valid value, as the legacy code did; none valid is
  unknown.
* A **dynamic limit** takes one side of a field's limits from another field
  of the same reading (MINERVA: the FLWO observers' ``sky_limit``), with
  offsets for the open and close limits and a sanity range; outside the
  range, or missing, the static limits apply.
* **Rain** is detected from the *increase* of a cumulative counter within a
  window (a decrease is a counter reset: history restarts there; a rise
  above ``max_step`` in one sample is a counter glitch: history restarts
  there too, with a warning), from a rate field above a threshold
  (``rain_rates``; optionally gated by humidity or consecutive polls,
  :class:`RainRateGate`), or from a source that flags rain itself. Rain
  holds the verdict unsafe for ``rain_hold`` seconds after the last
  detection -- if the source *enforces* rain. A source with
  ``enforce_rain`` false (shadow) is evaluated and held the same way, but
  only reported: "would close: rain ..." in the reasons and ``would_close``.
  ``enforce_rain_values`` false keeps a source's own rain flags (sentinels)
  shadow-only while its counters and rates are enforced.
* A **rain fault alarm** (:class:`RainFaultAlarm`) is raised in
  ``Evaluation.alarms`` when enforced rain has been held for a long time
  while the source's humidity stays low: a likely rain (or humidity) sensor
  fault for a human to check. It never lifts the hold.

The combiner: unsafe if any source is unsafe (advisory ones included) or rain
is being held; unknown -- which is unsafe -- if a required source is unknown
or every fetched (non-live) source is; safe otherwise.

A **shadow** source (``SourceSpec.shadow``; the all-sky cloud map) is judged
like any other and its status is in every :class:`Evaluation` (``sources``,
marked ``shadow``, and ``line()``), but it takes no part in the combiner:
not its state, not its reasons, not its rain.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from robofast.weather_sources import Reading

log = logging.getLogger(__name__)

SAFE, UNSAFE, UNKNOWN = "safe", "unsafe", "unknown"

Limit = tuple[float | None, float | None]


def _limit(value: Any, what: str) -> Limit:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{what}: a limit is [low, high] (null for open-ended)")
    lo, hi = (None if v is None else float(v) for v in value)
    if lo is not None and hi is not None and lo > hi:
        raise ValueError(f"{what}: low {lo} > high {hi}")
    return lo, hi


@dataclass(frozen=True)
class FieldLimits:
    open: Limit
    close: Limit

    @classmethod
    def parse(cls, spec: Mapping[str, Any], what: str) -> FieldLimits:
        extra = set(spec) - {"open", "close"}
        if extra or "open" not in spec:
            raise ValueError(f"{what}: needs 'open' (and optionally 'close'), got {sorted(spec)}")
        open_ = _limit(spec["open"], f"{what}.open")
        close = _limit(spec.get("close", spec["open"]), f"{what}.close")
        # Open limits must be at least as strict as close limits, or the
        # enclosure could open on conditions that would close it at once.
        if open_[0] is None and close[0] is not None:
            raise ValueError(f"{what}: open low limit looser than close")
        if open_[1] is None and close[1] is not None:
            raise ValueError(f"{what}: open high limit looser than close")
        if open_[0] is not None and close[0] is not None and open_[0] < close[0]:
            raise ValueError(f"{what}: open low limit looser than close")
        if open_[1] is not None and close[1] is not None and open_[1] > close[1]:
            raise ValueError(f"{what}: open high limit looser than close")
        return cls(open_, close)

    def violation(self, value: float, use_open: bool) -> str | None:
        lo, hi = self.open if use_open else self.close
        which = "open" if use_open else "close"
        if lo is not None and value < lo:
            return f"{value:g} < {lo:g} ({which} limit)"
        if hi is not None and value > hi:
            return f"{value:g} > {hi:g} ({which} limit)"
        return None


#: Default bound on a counter's rise between two samples (counter units, mm).
DEFAULT_MAX_STEP = 5.0


@dataclass(frozen=True)
class RainRule:
    #: Seconds of counter history to look back over.
    window: float
    #: Counter increase within the window that means "raining" (counter units).
    threshold: float
    #: A rise above this between two samples is a counter glitch, not rain:
    #: the history restarts there (a new baseline) with a warning. None: off.
    #: MINERVA's WXT510 sometimes falls back to an old value and jumps back
    #: (+131..+1547 mm in one poll), which the reset rule alone counted as rain.
    max_step: float | None = DEFAULT_MAX_STEP

    @classmethod
    def parse(cls, spec: Mapping[str, Any], what: str) -> RainRule:
        extra = set(spec) - {"window", "threshold", "max_step"}
        if extra:
            raise ValueError(f"{what}: unknown keys {sorted(extra)}")
        step = spec.get("max_step", DEFAULT_MAX_STEP)
        rule = cls(
            float(spec["window"]),
            float(spec["threshold"]),
            None if step is None else float(step),
        )
        if rule.window <= 0 or rule.threshold <= 0:
            raise ValueError(f"{what}: window and threshold must be > 0")
        if rule.max_step is not None and rule.max_step <= rule.threshold:
            raise ValueError(f"{what}: max_step must exceed threshold (or be null)")
        return rule


class RainCounter:
    """Rain from the increase of a cumulative counter over a window of data time."""

    def __init__(self, rule: RainRule, name: str = "counter") -> None:
        self.rule = rule
        self.name = name
        self.history: deque[tuple[float, float]] = deque()

    def add(self, when: datetime, value: float) -> str | None:
        """Record a sample; return a note if the counter was reset or jumped."""
        t = when.timestamp()
        note = None
        if self.history:
            last_t, last_v = self.history[-1]
            if t <= last_t:
                return None  # the same reading again (or older): nothing new
            if value < last_v:
                note = f"counter reset ({last_v:g} -> {value:g})"
                self.history.clear()
            elif self.rule.max_step is not None and value - last_v > self.rule.max_step:
                note = (
                    f"counter jump (+{value - last_v:g} in one sample, {last_v:g} -> {value:g},"
                    f" above max_step {self.rule.max_step:g}): new baseline, not rain"
                )
                log.warning("%s: %s", self.name, note)
                self.history.clear()
        self.history.append((t, value))
        while self.history and self.history[0][0] < t - self.rule.window:
            self.history.popleft()
        return note

    def increase(self) -> float:
        if not self.history:
            return 0.0
        return self.history[-1][1] - self.history[0][1]

    def rate(self) -> float | None:
        """Counter units per hour over the window, or None without two samples."""
        if len(self.history) < 2:
            return None
        (t0, v0), (t1, v1) = self.history[0], self.history[-1]
        return (v1 - v0) / (t1 - t0) * 3600.0

    def raining(self) -> bool:
        return self.increase() >= self.rule.threshold


def _keys(spec: Mapping[str, Any], allowed: set[str], what: str) -> None:
    if not isinstance(spec, Mapping):
        raise ValueError(f"{what}: must be a mapping")
    extra = set(spec) - allowed
    if extra:
        raise ValueError(f"{what}: unknown keys {sorted(extra)}")


@dataclass(frozen=True)
class RainRateGate:
    """When a ``rain_rates`` trigger (e.g. the WXT's rain_intensity > 0) counts.

    It counts if the source's humidity is at least ``humidity`` **or** the
    rate has been above its threshold in ``consecutive`` polls in a row
    (distinct readings; a gap longer than the source's ``stale_after``, or a
    missing value, restarts the count). Missing humidity: the consecutive
    path only. A lone dry impact (wind, insects) is not rain.
    """

    humidity_field: str = "humidity"
    #: Percent; None: no humidity path (consecutive polls only).
    humidity: float | None = 75.0
    consecutive: int = 3

    @classmethod
    def parse(cls, spec: Mapping[str, Any], what: str) -> RainRateGate:
        _keys(spec, {"humidity_field", "humidity", "consecutive"}, what)
        hum = spec.get("humidity", 75.0)
        gate = cls(
            humidity_field=str(spec.get("humidity_field", "humidity")),
            humidity=None if hum is None else float(hum),
            consecutive=int(spec.get("consecutive", 3)),
        )
        if gate.consecutive < 1:
            raise ValueError(f"{what}: consecutive must be >= 1")
        if gate.humidity is not None and not 0.0 <= gate.humidity <= 100.0:
            raise ValueError(f"{what}: humidity must be 0..100 (or null)")
        return gate


@dataclass(frozen=True)
class RainFaultAlarm:
    """Alarm (never a verdict change) when enforced rain has been held for
    more than ``after`` seconds while this source's humidity has stayed below
    ``humidity_below`` percent that whole time: rain in air that dry for that
    long means a faulty rain sensor (or humidity sensor) -- MINERVA's WXT510
    counted ~170 mm over 2 days at 9-34 % humidity in 2021-02/03."""

    humidity_field: str = "humidity"
    after: float = 7200.0
    humidity_below: float = 40.0

    @classmethod
    def parse(cls, spec: Mapping[str, Any], what: str) -> RainFaultAlarm:
        _keys(spec, {"humidity_field", "after", "humidity_below"}, what)
        alarm = cls(
            humidity_field=str(spec.get("humidity_field", "humidity")),
            after=float(spec.get("after", 7200.0)),
            humidity_below=float(spec.get("humidity_below", 40.0)),
        )
        if alarm.after <= 0:
            raise ValueError(f"{what}: after must be > 0")
        return alarm


@dataclass(frozen=True)
class DynamicLimit:
    """One side of a field's limits, taken from another field's value.

    ``value + open_offset`` is the open limit and ``value + close_offset``
    the close limit, on ``side`` ("high" or "low"). A value outside
    ``range`` (garbage, or a setting nobody should trust) or missing falls
    back to the static limits.
    """

    field: str
    side: str = "high"
    open_offset: float = 0.0
    close_offset: float = 0.0
    range: Limit = (None, None)

    @classmethod
    def parse(cls, spec: Mapping[str, Any], what: str) -> DynamicLimit | None:
        """None if ``enabled`` is false (the default: dynamic limits are opt-in)."""
        spec = dict(spec)
        enabled = bool(spec.pop("enabled", False))
        extra = set(spec) - {"field", "side", "open_offset", "close_offset", "range"}
        if extra or "field" not in spec:
            raise ValueError(f"{what}: needs 'field'; unknown keys {sorted(extra)}")
        dyn = cls(
            field=str(spec["field"]),
            side=str(spec.get("side", "high")),
            open_offset=float(spec.get("open_offset", 0.0)),
            close_offset=float(spec.get("close_offset", 0.0)),
            range=_limit(spec.get("range", [None, None]), f"{what}.range"),
        )
        if dyn.side not in ("high", "low"):
            raise ValueError(f"{what}: side must be 'high' or 'low'")
        # The open limit must be at least as strict as the close limit.
        if (dyn.side == "high" and dyn.open_offset > dyn.close_offset) or (
            dyn.side == "low" and dyn.open_offset < dyn.close_offset
        ):
            raise ValueError(f"{what}: open_offset looser than close_offset")
        return dyn if enabled else None

    def apply(self, static: FieldLimits, value: float | None) -> tuple[FieldLimits, str]:
        """(the limits to use, a note saying which)."""
        lo, hi = self.range
        if value is None or (lo is not None and value < lo) or (hi is not None and value > hi):
            shown = "missing" if value is None else f"{value:g} outside {list(self.range)}"
            return static, f"{self.field} {shown}: static limits"
        o, c = value + self.open_offset, value + self.close_offset
        if self.side == "high":
            limits = FieldLimits((static.open[0], o), (static.close[0], c))
        else:
            limits = FieldLimits((o, static.open[1]), (c, static.close[1]))
        return limits, f"{self.field}={value:g}: limits open {o:g}, close {c:g}"


@dataclass
class SourceSpec:
    """What the evaluator needs to know about one source."""

    name: str
    required: bool = True
    stale_after: float = 300.0
    live: bool = False
    limits: dict[str, FieldLimits] = field(default_factory=dict)
    #: group name -> fields in priority order; the first with a value decides.
    groups: dict[str, list[str]] = field(default_factory=dict)
    rain: dict[str, RainRule] = field(default_factory=dict)
    #: field -> threshold: rain while the field's value exceeds it (e.g. mm/h).
    rain_rates: dict[str, float] = field(default_factory=dict)
    #: False: this source's rain is evaluated and reported, never made unsafe.
    enforce_rain: bool = True
    #: False: the source's own rain flags (Reading.rain, e.g. a rain_values
    #: sentinel) stay shadow-only even while enforce_rain is true.
    enforce_rain_values: bool = True
    #: Gate on the rain_rates triggers (None: every rate above threshold counts).
    rain_rate_gate: RainRateGate | None = None
    #: Alarm on a long rain hold in dry air (None: off).
    rain_fault_alarm: RainFaultAlarm | None = None
    #: field -> a limit side taken from another field (see DynamicLimit).
    dynamic_limits: dict[str, DynamicLimit] = field(default_factory=dict)
    #: Logged with every evaluation, never part of the verdict.
    shadow: bool = False

    def __post_init__(self) -> None:
        if self.shadow and self.required:
            raise ValueError(f"source {self.name}: a shadow source cannot be required")
        unlimited = [f for f in self.dynamic_limits if f not in self.limits]
        if unlimited:
            raise ValueError(f"source {self.name}: dynamic limits without static ones: {unlimited}")
        grouped = [f for fields in self.groups.values() for f in fields]
        if len(grouped) != len(set(grouped)):
            raise ValueError(f"source {self.name}: a field is in more than one group")
        missing = [f for f in grouped if f not in self.limits]
        if missing:
            raise ValueError(f"source {self.name}: grouped fields without limits: {missing}")
        clash = set(self.groups) & (set(self.limits) | set(self.rain))
        if clash:
            raise ValueError(f"source {self.name}: group names clash with fields: {clash}")


@dataclass
class SourceStatus:
    name: str
    required: bool
    state: str
    reasons: list[str]
    #: Seconds since the data was measured (None: no data).
    age: float | None
    #: Measurement time of the data, if any.
    time: datetime | None
    #: Parsed values plus derived ones (group deciders, rain rates).
    values: dict[str, float | None]
    #: True when the data is fresh enough to be served and checked.
    fresh: bool
    notes: list[str] = field(default_factory=list)
    #: Fields measured at their own time (else ``time`` applies).
    field_times: dict[str, datetime] = field(default_factory=dict)
    #: Logged only: not part of the verdict.
    shadow: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "shadow": self.shadow,
            "required": self.required,
            "reasons": self.reasons,
            "age": None if self.age is None else round(self.age, 1),
            "time": None if self.time is None else self.time.isoformat(),
            "fresh": self.fresh,
            "values": self.values,
            "notes": self.notes,
            "field_times": {k: v.isoformat() for k, v in self.field_times.items()},
        }


@dataclass
class Evaluation:
    time: datetime
    state: str
    #: Which limits applied: "open" (the bridge was not safe) or "close".
    limits: str
    reasons: list[str]
    sources: dict[str, SourceStatus]
    rain_until: datetime | None = None
    #: What would make it unsafe if it were enforced (shadow rain); also in ``reasons``.
    would_close: list[str] = field(default_factory=list)
    #: For a human, never part of the verdict (e.g. a likely rain sensor fault).
    alarms: list[str] = field(default_factory=list)

    @property
    def safe(self) -> bool:
        return self.state == SAFE

    def as_dict(self) -> dict[str, Any]:
        return {
            "time": self.time.isoformat(),
            "safe": self.safe,
            "state": self.state,
            "limits": self.limits,
            "reasons": self.reasons,
            "rain_until": None if self.rain_until is None else self.rain_until.isoformat(),
            "would_close": self.would_close,
            "alarms": self.alarms,
            "sources": {k: v.as_dict() for k, v in self.sources.items()},
        }

    def line(self) -> str:
        """One log line: verdict, reasons, then each source's values."""
        head = f"{self.state.upper()} limits={self.limits}"
        why = "; ".join(self.reasons) if self.reasons else "-"
        parts = []
        for s in self.sources.values():
            age = "-" if s.age is None else f"{s.age:.0f}s"
            vals = " ".join(
                f"{k}={'NA' if v is None else f'{v:.6g}'}" for k, v in sorted(s.values.items())
            )
            tag = ",shadow" if s.shadow else ""
            parts.append(f"{s.name}[{s.state}{tag},age={age}]: {vals}".rstrip())
        if self.alarms:
            head += " alarms=[" + "; ".join(self.alarms) + "]"
        return f"{head} reasons=[{why}] | " + " | ".join(parts)


class Evaluator:
    """Judge readings against limits; keeps the hysteresis and rain state."""

    def __init__(
        self,
        sources: list[SourceSpec],
        *,
        rain_hold: float = 1800.0,
        max_clock_skew: float = 120.0,
    ) -> None:
        self.specs = {s.name: s for s in sources}
        if len(self.specs) != len(sources):
            raise ValueError("duplicate source names")
        self.rain_hold = rain_hold
        self.max_clock_skew = max_clock_skew
        #: The previous verdict was "safe": use the close limits.
        self.was_safe = False
        #: enforced -> (time of the last rain detection, why); False = shadow.
        self.rain: dict[bool, tuple[datetime, str]] = {}
        #: enforced -> the first detection of the current (or last) hold.
        self.rain_since: dict[bool, datetime] = {}
        self._counters = {
            (s.name, f): RainCounter(rule, f"{s.name}.{f}")
            for s in sources
            for f, rule in s.rain.items()
        }
        #: (source, rate field) -> (data time of the last poll above threshold, polls in a row).
        self._streaks: dict[tuple[str, str], tuple[float, int]] = {}
        #: source -> since when its humidity has been below the fault alarm's level.
        self._dry_since: dict[str, datetime] = {}
        #: Each source's last good reading: a failed fetch is judged on it
        #: until it is older than the source's stale_after (:meth:`_source`).
        self._last_good: dict[str, Reading] = {}

    def evaluate(self, now: datetime, readings: Mapping[str, Reading | str | None]) -> Evaluation:
        """``readings[name]`` is the latest Reading, an error message, or None."""
        use_open = not self.was_safe
        every = {
            name: self._source(spec, readings.get(name), now, use_open)
            for name, spec in self.specs.items()
        }
        for name, st in every.items():
            st.shadow = self.specs[name].shadow
        # Shadow sources are reported, never judged with the rest.
        statuses = {n: st for n, st in every.items() if not st.shadow}
        reasons: list[str] = []
        for s in statuses.values():
            tag = "" if s.required else " (advisory)"
            reasons += [f"{s.name}{tag}: {r}" for r in s.reasons]

        rain_until = self._rain_held(True, now)
        if rain_until is not None:
            reasons.append(self._rain_reason(True, rain_until))
        would_close = []
        shadow_until = self._rain_held(False, now)
        if shadow_until is not None:
            would_close.append(
                "would close: " + self._rain_reason(False, shadow_until) + " (rain not enforced)"
            )
            reasons += would_close

        fetched = [s for s in statuses.values() if not self.specs[s.name].live]
        if any(s.state == UNSAFE for s in statuses.values()) or rain_until is not None:
            state = UNSAFE
        elif not fetched or any(s.required and s.state == UNKNOWN for s in statuses.values()):
            state = UNKNOWN
        elif all(s.state == UNKNOWN for s in fetched):
            state = UNKNOWN
            reasons.append("every weather source is unknown")
        else:
            state = SAFE
        if not statuses:
            reasons.append("no sources configured")
        self.was_safe = state == SAFE
        return Evaluation(
            now,
            state,
            "open" if use_open else "close",
            reasons,
            every,
            rain_until,
            would_close,
            self._fault_alarms(now, every, rain_until),
        )

    def _fault_alarms(
        self, now: datetime, statuses: Mapping[str, SourceStatus], rain_until: datetime | None
    ) -> list[str]:
        """Rain held long in dry air: a likely sensor fault (the hold stays)."""
        alarms = []
        for name, spec in self.specs.items():
            fa = spec.rain_fault_alarm
            if fa is None:
                continue
            st = statuses[name]
            hum = st.values.get(fa.humidity_field) if st.fresh else None
            if hum is None or hum >= fa.humidity_below:
                self._dry_since.pop(name, None)  # not (known to be) dry
                continue
            when = st.field_times.get(fa.humidity_field, st.time) or now
            dry = self._dry_since.setdefault(name, when)
            if rain_until is None or True not in self.rain_since:
                continue
            held = self.rain_since[True]
            if (now - max(held, dry)).total_seconds() > fa.after:
                # Stable text (no running durations): the console keys alarms on it.
                alarms.append(
                    f"rain sensor fault? rain held since {held:%Y-%m-%dT%H:%M:%SZ} while"
                    f" {name}.{fa.humidity_field} < {fa.humidity_below:g}% since"
                    f" {dry:%Y-%m-%dT%H:%M:%SZ} (over {fa.after:g} s): check the rain"
                    " and humidity sensors; the rain hold stays"
                )
        return alarms

    @property
    def last_rain(self) -> datetime | None:
        """The last enforced rain detection (data time)."""
        return self.rain[True][0] if True in self.rain else None

    def _rain_held(self, enforced: bool, now: datetime) -> datetime | None:
        if enforced not in self.rain:
            return None
        until = self.rain[enforced][0] + timedelta(seconds=self.rain_hold)
        return until if now < until else None

    def _rain_reason(self, enforced: bool, until: datetime) -> str:
        when, why = self.rain[enforced]
        return f"rain: {why} at {when:%Y-%m-%dT%H:%M:%SZ}; holding until {until:%H:%M:%SZ}"

    # -- one source -------------------------------------------------------------

    def _rain(
        self, spec: SourceSpec, when: datetime, why: str, enforced: bool | None = None
    ) -> None:
        if spec.shadow:
            return  # never held, never reported as rain
        kind = spec.enforce_rain if enforced is None else enforced
        last = self.rain.get(kind)
        if last is None or when >= last[0]:
            if last is None or when >= last[0] + timedelta(seconds=self.rain_hold):
                self.rain_since[kind] = when  # a new hold starts
            self.rain[kind] = (when, why)

    def _streak(self, spec: SourceSpec, name: str, when: datetime) -> int:
        """Polls in a row (distinct readings) with ``name`` above its threshold."""
        key, t = (spec.name, name), when.timestamp()
        prev = self._streaks.get(key)
        if prev is not None and t <= prev[0]:
            return prev[1]  # the same reading again
        n = prev[1] + 1 if prev is not None and t - prev[0] <= spec.stale_after else 1
        self._streaks[key] = (t, n)
        return n

    def _source(
        self, spec: SourceSpec, reading: Reading | str | None, now: datetime, use_open: bool
    ) -> SourceStatus:
        def status(state: str, reasons: list[str], **kw: Any) -> SourceStatus:
            kw.setdefault("age", None)
            kw.setdefault("time", None)
            kw.setdefault("values", {})
            kw.setdefault("fresh", False)
            return SourceStatus(spec.name, spec.required, state, reasons, **kw)

        failed: str | None = None
        if isinstance(reading, str):
            # One failed fetch (night 2026-11-21, 02:12:44 UTC: one Redis
            # read timed out, the required source went UNKNOWN, and the roof
            # closed and reopened) is not a reason to close: the last good
            # reading is judged as before, and goes stale (UNKNOWN) at its
            # own stale_after. The failure is a note.
            failed = reading
            reading = self._last_good.get(spec.name)
            if reading is None:
                return status(UNKNOWN, [f"fetch failed: {failed}"])
        if reading is None:
            return status(UNKNOWN, ["no reading yet"])
        if failed is None:
            self._last_good[spec.name] = reading
        age = (now - reading.time).total_seconds()
        values: dict[str, float | None] = dict(reading.values)
        common = dict(age=age, time=reading.time, values=values, notes=list(reading.notes))
        if failed is not None:
            common["notes"].insert(0, f"fetch failed: {failed}; judging the last good reading")
        if age > spec.stale_after:
            why = f"stale: data {age:.0f} s old (limit {spec.stale_after:g} s)"
            if failed is not None:
                why += f"; fetch failed: {failed}"
            return status(UNKNOWN, [why], **common)
        if age < -self.max_clock_skew:
            return status(UNKNOWN, [f"timestamp {-age:.0f} s in the future"], **common)

        unsafe: list[str] = []
        unknown: list[str] = []
        # Fields with their own measurement time go stale on their own.
        field_times = dict(reading.field_times)
        stale: dict[str, str] = {}
        for name, when in field_times.items():
            f_age = (now - when).total_seconds()
            bound = reading.field_stale_after.get(name, spec.stale_after)
            if f_age > bound:
                stale[name] = f"stale: data {f_age:.0f} s old (limit {bound:g} s)"
            elif f_age < -self.max_clock_skew:
                stale[name] = f"timestamp {-f_age:.0f} s in the future"
            else:
                continue
            values[name] = None
            common["notes"].append(f"{name} {stale[name]}")
        if reading.rain:
            self._rain(
                spec,
                reading.time,
                f"{spec.name} reports rain",
                spec.enforce_rain and spec.enforce_rain_values,
            )
        grouped = {f for fields in spec.groups.values() for f in fields}

        def limits_for(name: str) -> FieldLimits:
            limits = spec.limits[name]
            dyn = spec.dynamic_limits.get(name)
            if dyn is None:
                return limits
            limits, note = dyn.apply(limits, values.get(dyn.field))
            common["notes"].append(f"{name}: {note}")
            return limits

        def check(label: str, name: str) -> None:
            value = values.get(name)
            if value is None:
                unknown.append(f"{label} {stale.get(name, 'missing')}")
                return
            bad = limits_for(name).violation(value, use_open)
            if bad:
                unsafe.append(f"{label}={bad}")

        for name in spec.limits:
            if name not in grouped:
                check(name, name)
        for group, fields in spec.groups.items():
            decider = next((f for f in fields if values.get(f) is not None), None)
            if decider is None:
                values[group] = None
                unknown.append(f"{group}: no sensor available ({', '.join(fields)})")
                continue
            values[group] = values[decider]
            if decider in field_times:
                field_times[group] = field_times[decider]
            common["notes"].append(f"{group} from {decider}")
            check(f"{group}({decider})", decider)
        # Missing rain data makes an enforcing source unknown; a shadow
        # source's rain fields are only reported, so their absence is a note.
        rain_gaps = unknown if spec.enforce_rain else common["notes"]
        gate = spec.rain_rate_gate
        for name, threshold in spec.rain_rates.items():
            value = values.get(name)
            if value is None or value <= threshold:
                self._streaks.pop((spec.name, name), None)
                if value is None:
                    rain_gaps.append(f"rain rate {name} {stale.get(name, 'missing')}")
                continue
            when = field_times.get(name, reading.time)
            why = f"{spec.name}.{name}={value:g} > {threshold:g}"
            if gate is not None:
                n = self._streak(spec, name, when)
                hum = values.get(gate.humidity_field)
                if gate.humidity is not None and hum is not None and hum >= gate.humidity:
                    why += f" ({gate.humidity_field} {hum:g} >= {gate.humidity:g})"
                elif n >= gate.consecutive:
                    why += f" ({n} polls in a row)"
                else:
                    if hum is None:
                        humid = f"{gate.humidity_field} missing: consecutive polls only"
                    elif gate.humidity is None:
                        humid = "no humidity path"
                    else:
                        humid = f"{gate.humidity_field} {hum:g} < {gate.humidity:g}"
                    common["notes"].append(
                        f"{why} not counted yet: poll {n} of {gate.consecutive} in a row, {humid}"
                    )
                    continue
            self._rain(spec, when, why)
        for name in spec.rain:
            counter = self._counters[(spec.name, name)]
            value = values.get(name)
            if value is None:
                rain_gaps.append(f"rain counter {name} {stale.get(name, 'missing')}")
                values[f"{name}_rate"] = None
                continue
            when = field_times.get(name, reading.time)
            note = counter.add(when, value)
            if note:
                common["notes"].append(f"{name}: {note}")
            values[f"{name}_rate"] = counter.rate()
            if counter.raining():
                self._rain(
                    spec,
                    when,
                    f"{spec.name}.{name} +{counter.increase():g} in {counter.rule.window:g} s",
                )
        state = UNSAFE if unsafe else UNKNOWN if unknown else SAFE
        return status(state, unsafe + unknown, fresh=True, field_times=field_times, **common)
