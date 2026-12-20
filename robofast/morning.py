"""The morning report and nightly QA (docs/morning_report.md).

After dawn, ``python -m robofast.morning`` reads what the night left
behind -- the plan record (``plan_record.py``: decisions, outcomes,
autofocus results, ToOs), the services' timeline logs (the supervisor's
and the sequencer's: enclosure open/close and why, weather, alarms, errors,
guiding and its acquisition method), the nightly frame index of each
telescope (``*.frames.jsonl``: frames, exposure, plate solves, zero
points) and the spectrograph's sidecars (``*.fits.json``: spectra and
calibrations, guiding, fiber flux) -- and writes a Markdown
report and its JSON next to each other (``report-<night>.md``/``.json``),
then sends it through the notifier's sinks.

Sections: the enclosure (open time, every close and why), weather
interruptions, time on sky per telescope, requests completed/failed,
autofocus (results and the seeing/FWHM trend), guiding (rms) and fiber flux
(the flux record: FAU guide frames), zero points per telescope and filter against the
previous nights' (``--history``: earlier reports) and, with
``--throughput``, the throughput monitor's trend per telescope and port
(docs/throughput.md), pointing (plate-solve
offsets, pointing-model alarms), acquisition methods, the spectrograph's
frames (science and calibrations by kind), the thermal enclosure (the
KiwiSpec service's ``thermal_enclosure.jsonl``), alarms and anomalies (errors,
gave up, preemptions, dropped telescopes, lost frames). A QA verdict lists
what needs a look.

Nothing here reads a device: it is a pure function of files
(:func:`build_report`), so it runs anywhere, at any time.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import bisect
import importlib
import itertools
import json
import logging
import math
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from robofast.clock import NightRule

log = logging.getLogger(__name__)

__all__ = ["QAConfig", "build_report", "main", "parse_timeline_log", "render_markdown"]

_LINE = re.compile(
    r"^(?P<ts>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+) \w+ robofast\.timeline: "
    r"(?P<source>\S+): (?P<what>\w+)(?: (?P<detail>\{.*\}))?\s*$"
)
#: The hold console's log line: ``operator pause by minerva-hp on ['t1', 't2']:
#: <reason> (preempted: {...})`` (robofast/console/hold.py).
_HOLD = re.compile(
    r"^(?P<ts>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+) \w+ robofast\.console\.hold: "
    r"operator (?P<action>\w+) by (?P<operator>\S+) on (?P<tels>\[[^\]]*\]): "
    r"(?P<reason>.*) \((?:preempted|was disabled): .*\)\s*$"
)
#: Its holds carried over a restart: ``operator holds carried over from <dir>: ['t4']``.
_HOLD_CARRIED = re.compile(
    r"^(?P<ts>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+) \w+ robofast\.console\.hold: "
    r"operator holds carried over from .*: (?P<tels>\[[^\]]*\])\s*$"
)


@dataclass
class QAConfig:
    """What makes the QA verdict ask for a look."""

    #: A zero point fainter than the history's median by this (mag): throughput lost.
    zp_drop: float = 0.3
    #: Guiding rms above this (arcsec).
    guide_rms: float = 1.0
    #: Median plate-solve offset above this (arcsec): pointing.
    pointing_offset: float = 30.0
    #: Autofocus failures at or above this count.
    autofocus_failures: int = 2


def parse_timeline_log(path: str | Path) -> list[dict[str, Any]]:
    """Timeline events (``robofast.timeline`` log lines) of a service's log,
    and its operator holds (``operator_hold``, :func:`_hold_event`)."""
    out = []
    try:
        lines = Path(path).read_text(errors="replace").splitlines()
    except OSError as exc:
        log.warning("%s: %s", path, exc)
        return out
    for line in lines:
        m = _LINE.match(line)
        if not m:
            hold = _hold_event(line) if "robofast.console.hold: operator " in line else None
            if hold is not None:
                out.append(hold)
            continue
        detail: Any = {}
        if m["detail"]:
            try:
                detail = ast.literal_eval(m["detail"])
            except (ValueError, SyntaxError):
                detail = {"raw": m["detail"][:200]}
        try:
            t = datetime.strptime(m["ts"], "%Y-%m-%d %H:%M:%S,%f")
        except ValueError:
            continue
        out.append({"t": t, "source": m["source"], "what": m["what"], "detail": detail})
    return out


def _hold_event(line: str) -> dict[str, Any] | None:
    """An operator hold (``robofast.console.hold``'s log line) as an
    ``operator_hold`` event: the hold console logs it, not the timeline,
    and a hold taken while no generation runs has no ``preempt_requested``
    that names it (onsky n20261215: T1/T2 paused 00:48 UTC)."""
    m = _HOLD.match(line) or _HOLD_CARRIED.match(line)
    if not m:
        return None
    try:
        t = datetime.strptime(m["ts"], "%Y-%m-%d %H:%M:%S,%f")
        tels = ast.literal_eval(m["tels"])
    except (ValueError, SyntaxError):
        return None
    if not isinstance(tels, list):
        return None
    groups = m.groupdict()
    detail = {
        "action": groups.get("action") or "carried_over",
        "operator": groups.get("operator"),
        "telescopes": [str(x) for x in tels],
        "reason": groups.get("reason") or "held before the service restarted",
    }
    return {"t": t, "source": "console.hold", "what": "operator_hold", "detail": detail}


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    out = []
    try:
        text = path.read_text()
    except OSError:
        return out
    for line in text.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _median(xs: list[float]) -> float | None:
    xs = [x for x in xs if isinstance(x, int | float) and math.isfinite(x)]
    return round(statistics.median(xs), 3) if xs else None


@dataclass
class _Inputs:
    night: str
    frames: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    sidecars: list[dict[str, Any]] = field(default_factory=list)
    plan: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    #: The throughput monitor's section (:func:`robofast.throughput.report_section`).
    throughput: dict[str, Any] | None = None
    #: The thermal enclosure's samples (``<night>/thermal_enclosure.jsonl``).
    enclosure: list[dict[str, Any]] = field(default_factory=list)
    #: The telemetry recorder's weather lines (``weather-<night>.jsonl``,
    #: docs/telemetry.md), each with ``_t``, its time (aware, UTC), sorted.
    weather: list[dict[str, Any]] = field(default_factory=list)
    #: The site's local zone (for the report's local times), if known.
    local_zone: Any = None


def _to_utc(t: datetime, zone: Any = None) -> datetime:
    """``t`` as an aware UTC time; a naive ``t`` is in ``zone`` (default:
    this host's local zone, which is what Python's logging writes)."""
    if t.tzinfo is None:
        t = t.replace(tzinfo=zone) if zone is not None else t.astimezone()
    return t.astimezone(UTC)


def _iso(t: datetime) -> str:
    """An event time in the report's JSON: ISO 8601, UTC (``+00:00``)."""
    return _to_utc(t).isoformat(timespec="milliseconds" if t.microsecond else "seconds")


def _in_night(t: datetime, night: str, rule: NightRule | None, zone: Any = None) -> bool:
    """Whether a time (aware, or naive in ``zone``, default the rule's) belongs to ``night``."""
    if rule is None:
        return True
    if t.tzinfo is None:
        t = t.replace(tzinfo=zone if zone is not None else rule.zone)
    return rule.name(t) == night


def read_weather(paths: list[str | Path], night: str) -> list[dict[str, Any]]:
    """The weather lines (docs/telemetry.md) of ``paths``: files, or
    directories holding ``weather-<night>.jsonl``; each line gets ``_t``
    (its ``t``, aware UTC). Sorted by time; lines without a time are dropped."""
    out = []
    for p in map(Path, paths):
        if p.is_dir():
            p = p / f"weather-{night}.jsonl"
        for r in _read_jsonl(p):
            try:
                r["_t"] = _to_utc(datetime.fromisoformat(str(r["t"])), UTC)
            except (KeyError, ValueError):
                continue
            out.append(r)
    out.sort(key=lambda r: r["_t"])
    return out


def gather(
    night: str,
    data_root: str | Path,
    *,
    plan_records: list[str | Path] = (),
    logs: list[str | Path] = (),
    history: str | Path | None = None,
    night_rule: NightRule | None = None,
    log_zone: Any = None,
    weather: list[str | Path] = (),
) -> _Inputs:
    """Read the night's files (module doc).

    Service logs run across nights, so only their events of ``night`` are
    kept: those that ``night_rule`` names ``night``, their timestamps read in
    ``log_zone`` (default: the rule's zone; without a rule, this host's
    zone). Without a rule every event is kept (a simulated night's logs
    carry host times, not the night's). Event times become aware UTC.

    ``weather``: the telemetry recorder's weather files (or directories
    holding ``weather-<night>.jsonl``): the bridge's reasons behind each
    unsafe verdict, and the weather plot."""
    root = Path(data_root)
    inp = _Inputs(night)
    zone = log_zone if log_zone is not None else (night_rule.zone if night_rule else None)
    inp.local_zone = night_rule.zone if night_rule is not None else log_zone
    for p in sorted(root.rglob(f"{night}/*.frames.jsonl")):
        inp.frames[p.parent.parent.name] = _read_jsonl(p)
    for p in sorted(root.rglob(f"{night}/*.fits.json")):
        try:
            inp.sidecars.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            continue
    for p in sorted(root.rglob(f"{night}/thermal_enclosure.jsonl")):
        inp.enclosure += _read_jsonl(p)
    inp.enclosure.sort(key=lambda r: str(r.get("time")))
    for p in plan_records:
        inp.plan += _read_jsonl(Path(p))
    for p in logs:
        for e in parse_timeline_log(p):
            e["t"] = _to_utc(e["t"], zone)
            if _in_night(e["t"], night, night_rule):
                inp.events.append(e)
    inp.events.sort(key=lambda e: e["t"])
    inp.weather = read_weather(list(weather), night)
    if history is not None:
        for p in sorted(Path(history).glob("report-*.json")):
            if p.name == f"report-{night}.json":
                continue
            try:
                inp.history.append(json.loads(p.read_text()))
            except (OSError, ValueError):
                continue
    return inp


#: Timeline events that say why an enclosure is about to close: the last
#: one since it opened is the close's "why" (a ``lease_released`` only if
#: nothing else said why: the sequencer releases after its ``idle_release``).
_CLOSE_REASONS = (
    "unsafe",
    "lease_revoked",
    "idle_release",
    "close_requested",
    "close_without_park_wait",
    "lease_released",
    "plan_exhausted",
    "night_over",
)


def enclosure_of(source: str) -> str:
    """The enclosure a timeline source belongs to: ``aqawan1`` for
    ``aqawan1``, ``aqawan1-sequencer`` and ``aqawan1-sequencer/observe#1``."""
    return source.split("/")[0].removesuffix("-sequencer")


@dataclass
class _EnclosureState:
    opened: datetime | None = None
    reason: str | None = None
    #: The latest ``unsafe`` event since the enclosure opened.
    unsafe: dict[str, Any] | None = None
    intervals: list[tuple[datetime, datetime]] = field(default_factory=list)


def _why(what: str, d: dict[str, Any]) -> str:
    """A close reason, said for people."""
    if what == "idle_release" and isinstance(d.get("idle_for"), dict):
        idle = ", ".join(
            f"{t} {s:.0f} s" if isinstance(s, int | float) else f"{t} {s}"
            for t, s in d["idle_for"].items()
        )
        return f"idle_release: telescopes idle ({idle})"
    if what == "lease_released":
        return f"lease_released: lease {d.get('lease')} released by its holder"
    if what == "plan_exhausted":
        return "plan_exhausted: nothing left to observe"
    if what == "night_over":
        return "night_over: the night ended"
    text = d.get("reason") or d.get("why")
    if not text:
        text = ", ".join(f"{k}={v}" for k, v in d.items() if k != "level") or "-"
    return f"{what}: {text}"[:200]


def _monitor_unsafe(reason: str) -> bool:
    """Whether a reason is the safety monitor's bare verdict (which the
    weather bridge's reasons explain): ``SafetyMonitor.IsSafe=False``."""
    return "SafetyMonitor.IsSafe" in reason or reason.strip() in ("unsafe", "")


class _WeatherIndex:
    """The weather lines by time: the bridge's reasons near an event."""

    #: Without two lines to measure it: the recorder's default (60 s).
    DEFAULT_INTERVAL = 60.0

    def __init__(self, lines: list[dict[str, Any]]) -> None:
        self.lines = lines
        self.times = [r["_t"] for r in lines]
        gaps = [(b - a).total_seconds() for a, b in itertools.pairwise(self.times)]
        gaps = [g for g in gaps if g > 0]
        #: How far (s) from an event a line may be: two poll intervals.
        self.window = 2 * (statistics.median(gaps) if gaps else self.DEFAULT_INTERVAL)

    def near(self, t: datetime) -> list[dict[str, Any]]:
        """The lines within :attr:`window` of ``t``, nearest first."""
        lo = bisect.bisect_left(self.times, t - timedelta(seconds=self.window))
        hi = bisect.bisect_right(self.times, t + timedelta(seconds=self.window))
        return sorted(self.lines[lo:hi], key=lambda r: abs((r["_t"] - t).total_seconds()))

    @staticmethod
    def bridge(line: dict[str, Any], enclosure: str) -> dict[str, Any] | None:
        """An enclosure's bridge status in a weather line (``same_as`` followed)."""
        encs = line.get("enc") or {}
        entry = encs.get(enclosure)
        for _ in range(4):  # an enclosure reading the same bridge as another
            bridge = (entry or {}).get("bridge")
            if isinstance(bridge, dict) and bridge.get("same_as"):
                entry = encs.get(bridge["same_as"])
            else:
                break
        bridge = (entry or {}).get("bridge") if isinstance(entry, dict) else None
        return bridge if isinstance(bridge, dict) else None

    def cause(self, event: dict[str, Any], enclosure: str) -> list[str] | None:
        """Why the safety monitor said unsafe at ``event``: the supervisor's
        own ``why`` (the bridge's reasons it read then), else the bridge's
        reasons in the weather line nearest the event that has any (within
        :attr:`window`: the verdict may change between two lines); None if
        no line is near."""
        why = (event.get("detail") or {}).get("why")
        if isinstance(why, list) and why:
            return [str(x) for x in why]
        bridges = [b for b in (self.bridge(r, enclosure) for r in self.near(event["t"])) if b]
        if not bridges:
            return None
        for b in bridges:
            reasons = b.get("reasons") if b.get("ok", True) else None
            if isinstance(reasons, list) and reasons:
                return [str(x) for x in reasons]
        if not bridges[0].get("ok", True):
            return ["the weather bridge did not answer"]
        return [f"the weather bridge gave no reason (state {bridges[0].get('state')})"]


def build_report(inp: _Inputs, qa: QAConfig | None = None) -> dict[str, Any]:
    """The report as a dict (the JSON); :func:`render_markdown` formats it."""
    qa = qa or QAConfig()
    ev = [{**e, "t": _to_utc(e["t"])} for e in inp.events]
    rep: dict[str, Any] = {"night": inp.night, "generated": datetime.now(UTC).isoformat()}
    if inp.local_zone is not None:
        rep["local_zone"] = str(inp.local_zone)
    wx = _WeatherIndex(inp.weather)

    # -- the enclosures: each one's openings, and why each close --
    states: dict[str, _EnclosureState] = {}
    closes = []
    for e in ev:
        w, d = e["what"], e["detail"]
        st = states.setdefault(enclosure_of(e["source"]), _EnclosureState())
        if w == "unsafe":
            st.unsafe = e
        if w in _CLOSE_REASONS and (w != "lease_released" or st.reason is None):
            st.reason = _why(w, d)
        if w == "enclosure_open" and st.opened is None:
            st.opened, st.reason, st.unsafe = e["t"], None, None
        elif w == "enclosure_closed" and st.opened is not None:
            st.intervals.append((st.opened, e["t"]))
            close = {
                "time": _iso(e["t"]),
                "enclosure": enclosure_of(e["source"]),
                "why": st.reason or "end of observing",
            }
            if _monitor_unsafe(close["why"]):
                at = st.unsafe if st.unsafe is not None else e
                cause = wx.cause(at, close["enclosure"])
                if cause is not None:
                    close["cause"] = cause
            closes.append(close)
            st.opened, st.reason, st.unsafe = None, None, None
    for st in states.values():
        if st.opened is not None and ev:
            st.intervals.append((st.opened, ev[-1]["t"]))
    by_enc = {
        name: {
            "open_seconds": round(sum((b - a).total_seconds() for a, b in st.intervals), 1),
            "openings": len(st.intervals),
        }
        for name, st in sorted(states.items())
        if st.intervals
    }
    rep["enclosure"] = {
        "open_seconds": round(sum(x["open_seconds"] for x in by_enc.values()), 1),
        "openings": sum(x["openings"] for x in by_enc.values()),
        "closes": closes,
        "by_enclosure": by_enc,
    }
    # Unattended with no hardware watchdog (the site's opt-in; docs/modes.md):
    # the supervisor's ``unwatched`` events, said first in the report.
    unwatched = [e for e in ev if e["what"] == "unwatched"]
    rep["unwatched"] = (
        None
        if not unwatched
        else {
            "active": any(e["detail"].get("active") for e in unwatched),
            "events": [
                {"time": _iso(e["t"]), "source": e["source"], **e["detail"]} for e in unwatched
            ],
        }
    )
    rep["weather"] = []
    for e in ev:
        if e["what"] not in ("unsafe", "weather_unsafe"):
            continue
        item = {"time": _iso(e["t"]), "enclosure": enclosure_of(e["source"]), "detail": e["detail"]}
        if _monitor_unsafe(str(e["detail"].get("reason", "unsafe"))):
            cause = wx.cause(e, item["enclosure"])
            if cause is not None:
                item["cause"] = cause
        rep["weather"].append(item)

    # -- telescopes: time on sky, zero points, pointing --
    tels: dict[str, Any] = {}
    for tel, frames in sorted(inp.frames.items()):
        light = [f for f in frames if f.get("imagetyp") in ("LIGHT", "FOCUS")]
        zps: dict[str, list[float]] = defaultdict(list)
        offsets = []
        solved = 0
        for f in light:
            s = f.get("solve") or {}
            if s.get("solved"):
                solved += 1
                if s.get("offset_arcsec") is not None:
                    offsets.append(float(s["offset_arcsec"]))
                if (s.get("zp") or {}).get("zp") is not None:
                    zps[str(f.get("filter"))].append(float(s["zp"]["zp"]))
        tels[tel] = {
            "frames": len(frames),
            "light_frames": len(light),
            "exposure_seconds": round(sum(float(f.get("exptime") or 0) for f in light), 1),
            "solved": solved,
            "pointing_offset_median": _median(offsets),
            "zero_points": {k: _median(v) for k, v in zps.items()},
        }
    for sc in inp.sidecars:
        if sc.get("kind") == "science":
            for t in sc.get("telescopes") or []:
                tt = tels.setdefault(t, {"frames": 0, "light_frames": 0, "exposure_seconds": 0.0})
                tt["spectrum_seconds"] = round(
                    tt.get("spectrum_seconds", 0.0) + float(sc.get("exptime") or 0), 1
                )
    # Zero points against the history.
    for tel, tt in tels.items():
        for flt, zp in (tt.get("zero_points") or {}).items():
            past = [
                h["telescopes"][tel]["zero_points"][flt]
                for h in inp.history
                if (h.get("telescopes", {}).get(tel, {}).get("zero_points") or {}).get(flt)
                is not None
            ]
            ref = _median(past)
            if ref is not None and zp is not None:
                tt.setdefault("zero_point_change", {})[flt] = round(zp - ref, 3)
    rep["telescopes"] = tels
    if inp.throughput is not None:
        rep["throughput"] = inp.throughput

    # -- requests --
    outcomes = Counter()
    failed = []
    for r in inp.plan:
        if r.get("kind") == "outcome":
            outcomes[r.get("outcome")] += 1
            if r.get("outcome") == "failed":
                failed.append({k: r.get(k) for k in ("telescope", "request", "observation")})
    # Configurations no telescope could do (dispatch's "refused").
    refused = [
        {k: r.get(k) for k in ("request", "config", "reason")}
        for r in inp.plan
        if r.get("kind") == "refused"
    ]
    rep["requests"] = {
        "outcomes": dict(outcomes),
        "failed": failed,
        "refused": refused,
        "too": sum(1 for r in inp.plan if r.get("kind") == "too"),
        "preemptions": sum(1 for r in inp.plan if r.get("kind") == "preempt"),
    }

    # -- autofocus and seeing --
    af = [r for r in inp.plan if r.get("kind") == "autofocus"]
    rep["autofocus"] = {
        "runs": len(af),
        "failed": sum(1 for r in af if not r.get("success")),
        "results": [
            {
                k: (round(r[k], 3) if isinstance(r.get(k), float) else r.get(k))
                for k in ("t", "telescope", "success", "used", "focus", "seeing", "message")
            }
            for r in af
        ],
        "seeing_trend": [
            [r.get("t"), round(r["seeing"], 2)] for r in af if isinstance(r.get("seeing"), float)
        ],
    }

    # -- guiding, fiber flux, acquisition --
    rms: dict[str, list[float]] = defaultdict(list)
    for sc in inp.sidecars:
        for t, g in (sc.get("guide") or {}).items():
            v = ((g or {}).get("telemetry") or {}).get("residual_rms_arcsec")
            if isinstance(v, int | float):
                rms[t].append(float(v))
    science = [sc for sc in inp.sidecars if sc.get("kind") == "science"]
    # The flux record's counts per second: the FAU guide frames' (relative,
    # docs/kiwispec.md), or a legacy exposure meter's.
    flux = [
        float(sc.get("fau_counts") or sc["expmeter_counts"]) / float(sc["exptime"])
        for sc in science
        if (sc.get("fau_counts") or sc.get("expmeter_counts")) and sc.get("exptime")
    ]
    acq = Counter(
        e["detail"].get("acq_method") for e in ev if e["what"] == "guiding" and e["detail"]
    )
    acq.pop(None, None)
    rep["guiding"] = {
        "rms_arcsec_median": {t: _median(v) for t, v in rms.items()},
        "fiber_flux_median": _median(flux),
        "acquisition_methods": dict(acq),
    }

    # -- spectrograph frames --
    kinds = Counter(sc.get("kind") for sc in inp.sidecars)
    rep["spectrograph"] = {"frames": dict(kinds), "science": len(science)}

    rep["thermal_enclosure"] = enclosure_section(inp.enclosure)

    # -- alarms and anomalies --
    def pick(*names: str) -> list[dict[str, Any]]:
        return [
            {"time": _iso(e["t"]), "source": e["source"], "what": e["what"], **e["detail"]}
            for e in ev
            if e["what"] in names
        ]

    rep["alarms"] = pick("alarm", "giving_up", "frame_write_failed", "quarantined")
    rep["anomalies"] = pick(
        "telescope_error",
        "spectrum_dropped",
        "recovery_done",
        "observation_failed",
        "observation_unsupported",
    )

    # -- the QA verdict --
    look = []
    for tel, tt in tels.items():
        for flt, dz in (tt.get("zero_point_change") or {}).items():
            if dz < -qa.zp_drop:
                look.append(f"{tel} {flt}: zero point {dz:+.2f} mag vs history (throughput?)")
        po = tt.get("pointing_offset_median")
        if po is not None and po > qa.pointing_offset:
            look.append(f"{tel}: median pointing offset {po:.0f} arcsec")
    look += (inp.throughput or {}).get("look_at", [])
    for t, v in rep["guiding"]["rms_arcsec_median"].items():
        if v is not None and v > qa.guide_rms:
            look.append(f"{t}: guiding rms {v:.2f} arcsec")
    if rep["autofocus"]["failed"] >= qa.autofocus_failures:
        look.append(f"{rep['autofocus']['failed']} autofocus runs failed")
    if any(a["what"] == "giving_up" for a in rep["alarms"]):
        look.append("a telescope gave up for the night")
    if rep["requests"]["failed"]:
        look.append(f"{len(rep['requests']['failed'])} observations failed")
    te = rep["thermal_enclosure"]
    if te and te["off_setpoint_samples"]:
        look.append(
            f"thermal enclosure off its set point in {te['off_setpoint_samples']} of"
            f" {te['samples']} samples (worst inside - set point"
            f" {te['worst_inside_minus_setpoint']} C)"
        )
    rep["qa"] = {"ok": not look, "look_at": look}
    return rep


def enclosure_section(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The thermal enclosure over the night, from the KiwiSpec service's
    samples (docs/kiwispec.md, "The thermal enclosure"); None without any."""
    if not rows:
        return None

    def col(key: str) -> list[float]:
        return [
            float(r[key])
            for r in rows
            if isinstance(r.get(key), int | float) and math.isfinite(r[key])
        ]

    def span(key: str) -> dict[str, float | None]:
        xs = col(key)
        return {
            "min": round(min(xs), 3) if xs else None,
            "median": _median(xs),
            "max": round(max(xs), 3) if xs else None,
        }

    diffs = col("inside_minus_setpoint")
    times = []
    for r in rows:
        try:
            times.append(datetime.fromisoformat(str(r["time"])))
        except (KeyError, ValueError):
            continue
    gaps = [(b - a).total_seconds() for a, b in itertools.pairwise(times)]
    return {
        "samples": len(rows),
        "first": rows[0].get("time"),
        "last": rows[-1].get("time"),
        "setpoint": span("setpoint"),
        "inside_avg": span("inside_avg"),
        "air_avg": span("air_avg"),
        "outside_avg": span("outside_avg"),
        "controller": span("controller"),
        "worst_inside_minus_setpoint": max(diffs, key=abs) if diffs else None,
        "off_setpoint_samples": sum(
            # checks()' "inside average ... off by" warning (not the NaN one)
            1
            for r in rows
            if any("off by" in str(w) for w in r.get("warnings") or [])
        ),
        "longest_gap_minutes": round(max(gaps) / 60, 1) if gaps else None,
    }


def _hm(seconds: float) -> str:
    return f"{int(seconds // 3600)}h{int(seconds % 3600 // 60):02d}m"


def _zone(name: Any) -> Any:
    try:
        return ZoneInfo(str(name)) if name else None
    except (ValueError, KeyError, OSError):
        return None


def _when(s: Any, zone: Any = None) -> str:
    """A report time for people: ``2026-12-15 01:46:25Z``, with the local
    time after it when ``zone`` is given (``(18:46 MST)``). A time without a
    zone is shown as it is."""
    try:
        t = datetime.fromisoformat(str(s))
    except ValueError:
        return str(s)
    if t.tzinfo is None:
        return str(s)
    out = t.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%SZ")
    if zone is not None:
        out += f" ({t.astimezone(zone).strftime('%H:%M %Z')})"
    return out


def _cause(item: dict[str, Any]) -> str:
    cause = item.get("cause")
    return f" -- weather bridge: {'; '.join(cause)}" if cause else ""


def render_markdown(rep: dict[str, Any]) -> str:
    """The report for people (Markdown)."""
    zone = _zone(rep.get("local_zone"))
    L: list[str] = [f"# Morning report {rep['night']}", ""]
    L += [
        "Times are UTC (Z)"
        + (f"; local times ({rep['local_zone']}) in parentheses." if zone else "."),
        "",
    ]
    qa = rep["qa"]
    L += ["**QA: all good**" if qa["ok"] else "**QA: needs a look**", ""]
    L += [f"- {x}" for x in qa["look_at"]] + ([""] if qa["look_at"] else [])
    uw = rep.get("unwatched")
    if uw and uw["active"]:
        modes = sorted({str(e.get("mode")) for e in uw["events"] if e.get("active")})
        L += [
            "**WARNING: the enclosure ran unattended with NO hardware watchdog** (mode"
            f" {', '.join(modes)}; the site's safety.allow_unattended_without_watchdog):"
            " nothing would have closed it had the safety supervisor died. docs/modes.md.",
            "",
        ]
    enc = rep["enclosure"]
    per = enc.get("by_enclosure") or {}
    each = (
        " ("
        + "; ".join(f"{n}: {_hm(x['open_seconds'])} in {x['openings']}" for n, x in per.items())
        + ")"
        if len(per) > 1
        else ""
    )
    L += [
        "## Enclosure",
        "",
        f"Open {_hm(enc['open_seconds'])} in {enc['openings']} opening(s){each}.",
        "",
    ]
    L += [
        f"- closed {_when(c['time'], zone)}"
        + (f" {c['enclosure']}" if c.get("enclosure") else "")
        + f": {c['why']}{_cause(c)}"
        for c in enc["closes"]
    ] + [""]
    if rep["weather"]:
        L += ["## Weather interruptions", ""]
        L += [
            f"- {_when(w['time'], zone)}"
            + (f" {w['enclosure']}" if w.get("enclosure") else "")
            + f": {w['detail'].get('reason') or w['detail']}{_cause(w)}"
            for w in rep["weather"]
        ] + [""]
    L += [
        "## Telescopes",
        "",
        "| telescope | light frames | exposure | spectra | solved | pointing offset (median)"
        " | zero points (change) |",
        "|---|---|---|---|---|---|---|",
    ]
    for t, tt in rep["telescopes"].items():
        zp = ", ".join(
            f"{k}: {v}" + (f" ({tt['zero_point_change'][k]:+.2f})" if k in tt.get(
                "zero_point_change", {}) else "")
            for k, v in (tt.get("zero_points") or {}).items()
        )  # fmt: skip
        L.append(
            f"| {t} | {tt.get('light_frames', 0)} | {tt.get('exposure_seconds', 0)} s | "
            f"{tt.get('spectrum_seconds', 0)} s | {tt.get('solved', 0)} | "
            f"{tt.get('pointing_offset_median')} | {zp or '-'} |"
        )
    if rep.get("throughput"):
        from robofast.throughput import render_markdown as throughput_markdown

        L += ["", *throughput_markdown(rep["throughput"])]
    rq = rep["requests"]
    L += ["", "## Requests", "", f"Outcomes: {rq['outcomes']}; ToOs {rq['too']};"
          f" preemptions {rq['preemptions']}.", ""]  # fmt: skip
    L += [f"- failed: {f}" for f in rq["failed"]]
    L += [f"- refused: {f}" for f in rq.get("refused", [])]
    af = rep["autofocus"]
    L += ["", "## Autofocus", "", f"{af['runs']} run(s), {af['failed']} failed.", ""]
    L += [
        f"- {r['t']} {r['telescope']}: {'ok' if r['success'] else 'FAILED'} {r.get('used')}"
        f" focus {r.get('focus')} seeing {r.get('seeing')}"
        for r in af["results"]
    ]
    g = rep["guiding"]
    L += [
        "",
        "## Guiding and fiber",
        "",
        f"Guiding rms (median, arcsec): {g['rms_arcsec_median']}; fiber flux (median"
        f" flux-record counts/s): {g['fiber_flux_median']}; acquisition methods:"
        f" {g['acquisition_methods'] or '-'}.",
        "",
        "## Spectrograph",
        "",
        f"Frames by kind: {rep['spectrograph']['frames']}.",
        "",
    ]
    te = rep.get("thermal_enclosure")
    if te:
        L += [
            "## Thermal enclosure",
            "",
            f"{te['samples']} samples, {te['first']} .. {te['last']} (longest gap"
            f" {te['longest_gap_minutes']} min); {te['off_setpoint_samples']} off the set point.",
            "",
            "| C | min | median | max |",
            "|---|---|---|---|",
        ]
        for k in ("setpoint", "inside_avg", "air_avg", "outside_avg", "controller"):
            v = te[k]
            L.append(f"| {k} | {v['min']} | {v['median']} | {v['max']} |")
        L += ["", f"Worst inside - set point: {te['worst_inside_minus_setpoint']} C.", ""]
    L += ["## Alarms", ""]
    L += _grouped(rep["alarms"], _say)
    L += ["", "## Anomalies", ""]
    L += _grouped(rep["anomalies"], lambda a: a.get("error") or a.get("telescope", ""))
    plots = rep.get("plots")
    if plots:
        L += ["", "## Plots", ""]
        L += [f"![{Path(f).stem}]({Path(f).name})" for f in plots.get("files") or []]
        if plots.get("skipped"):
            L.append(f"Plots skipped: {plots['skipped']}.")
        st = plots.get("stamps")
        if st:
            L += [
                "",
                f"Spectrum stamps: {st.get('drawn', 0)} of {st.get('frames', 0)} frames"
                f" (rows/columns {st.get('region')}) from {st.get('raw_dir')}"
                + (f"; test frames: {len(st['test_frames'])}" if st.get("test_frames") else "")
                + ".",
            ]
            L += [f"- {n}" for n in st.get("notes") or []]
    return "\n".join(L) + "\n"


def _grouped(items: list[dict[str, Any]], say: Callable[[dict[str, Any]], Any]) -> list[str]:
    """One line per distinct (source, what, message), in order of first
    appearance, with the count and the last time when it repeated. A flaky
    link repeats the same alarm hundreds of times a night (12-10: 1200 lines,
    222 kB of a 244 kB report); the JSON report keeps every event. Numbers
    in the message (seconds, counts) do not split a group."""
    groups: dict[tuple[str, str, str], list[Any]] = {}
    for a in items:
        text = str(say(a))
        key = (a["source"], a["what"], re.sub(r"\d+(\.\d+)?", "#", text))
        if key in groups:
            groups[key][1] = a["time"]
            groups[key][2] += 1
        else:
            groups[key] = [a["time"], a["time"], 1, a, text]
    if not groups:
        return ["None."]
    out = []
    for first, last, n, a, text in groups.values():
        when = _when(first) if n == 1 else f"{_when(first)} .. {_when(last)} ({n}x)"
        out.append(f"- {when} {a['source']} {a['what']}: {text}")
    return out


def _say(a: dict[str, Any]) -> str:
    for k in ("text", "message", "reason", "error", "alarm"):
        if a.get(k):
            return str(a[k])[:200]
    return ", ".join(f"{k}={v}" for k, v in a.items() if k not in ("time", "source", "what"))[:200]


async def notify(
    text: str,
    subject: str,
    notifier_config: str | Path,
    level: str,
    attachments: list[str | Path] = (),
) -> dict[str, str]:
    """Send the report through every sink of a notifier config, with
    ``attachments`` (files: the email sink attaches them; the others ignore
    them). Returns each sink's outcome (``"sent"`` or the error); every
    outcome is logged."""
    from robofast.notifier.core import Notification
    from robofast.notifier.service import build_sink_workers

    p = Path(notifier_config)
    raw = json.loads(await asyncio.to_thread(p.read_text))
    workers = build_sink_workers(raw.get("sinks"), p.parent)
    n = Notification(
        "report", level, subject, text, time.time(), attachments=tuple(map(str, attachments))
    )
    outcome: dict[str, str] = {}
    for i, w in enumerate(workers):
        name = str(getattr(w.sink, "name", None) or f"sink{i}")
        try:
            await asyncio.wait_for(w.sink.send(n), 60)
            outcome[name] = "sent"
            log.info("report %r sent via %s", subject, name)
        except Exception as exc:
            outcome[name] = f"{type(exc).__name__}: {exc}"[:300]
            log.error("report %r via %s failed: %s", subject, name, exc)
    if not workers:
        log.error("report %r: the notifier config %s has no sinks", subject, p)
    return outcome


def _plots(
    inp: _Inputs,
    out: Path,
    weather_config: str | None,
    *,
    raw_dir: str | None = None,
    stamp_region: Any = None,
    stamp_max: int = 36,
) -> tuple[dict[str, Any], list[Path]]:
    """The night's PNGs in ``out`` (robofast.morning_plots; with
    ``raw_dir``, the spectrum stamps, robofast.morning_stamps): the
    report's ``plots`` section and the files. Never raises: a missing
    matplotlib or a failed plot is said in the section, and the report goes
    out without."""
    try:
        morning_plots = importlib.import_module("robofast.morning_plots")
    except ImportError as exc:  # matplotlib missing
        log.warning("plots skipped: %s", exc)
        return {"files": [], "skipped": f"matplotlib is not installed ({exc})"}, []
    try:
        files = morning_plots.write_plots(inp, out, weather_config=weather_config)
    except Exception as exc:
        log.exception("plots failed")
        files = []
        section: dict[str, Any] = {"skipped": f"plotting failed: {type(exc).__name__}: {exc}"}
    else:
        section = {}
        if not inp.weather:
            section["skipped"] = "no weather plot: no weather record (--weather)"
    if raw_dir:
        try:
            stamps = importlib.import_module("robofast.morning_stamps")
            png, section["stamps"] = stamps.stamps_figure(
                inp.sidecars,
                inp.night,
                raw_dir,
                out / f"stamps-{inp.night}.png",
                region=stamp_region,
                max_frames=stamp_max,
            )
            if png is not None:
                files.append(png)
        except Exception as exc:
            log.exception("spectrum stamps failed")
            section["stamps"] = {"notes": [f"stamps failed: {type(exc).__name__}: {exc}"]}
    section["files"] = [p.name for p in files]
    return section, files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m robofast.morning")
    ap.add_argument("--night", required=True, help="nYYYYMMDD")
    ap.add_argument("--data-root", required=True)
    ap.add_argument("--plan-record", action="append", default=[])
    ap.add_argument("--log", action="append", default=[], help="a service log (timeline lines)")
    ap.add_argument("--history", default=None, help="directory of earlier report-*.json")
    ap.add_argument("--out", required=True, help="directory for report-<night>.md/.json")
    ap.add_argument("--notifier", default=None, help="notifier config: send the report")
    ap.add_argument(
        "--site-config",
        default=None,
        help="a config with the site's 'site' section: keep only --night's log events",
    )
    ap.add_argument(
        "--log-timezone",
        default=None,
        help="IANA zone of the logs' timestamps (default: the site's zone)",
    )
    ap.add_argument(
        "--throughput", default=None, help="throughput config: ingest the night, add its section"
    )
    ap.add_argument(
        "--weather",
        action="append",
        default=[],
        help="the telemetry recorder's weather-<night>.jsonl, or its directory: why each"
        " unsafe, and the weather plot",
    )
    ap.add_argument(
        "--weather-config",
        default=None,
        help="the weather bridge's config: its open/close limits on the weather plot",
    )
    ap.add_argument("--no-plots", action="store_true", help="no PNG plots")
    ap.add_argument(
        "--raw-dir",
        default=None,
        help="the spectrograph's raw data (its night directories, read only): the"
        " spectrum postage stamps (stamps-<night>.png)",
    )
    ap.add_argument(
        "--stamp-region",
        default="905:987,950:1051",
        help="the stamps' rows and columns, y0:y1,x0:x1 (0-based, end exclusive)",
    )
    ap.add_argument("--stamp-max", type=int, default=36, help="at most this many stamps")
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    region = None
    if args.raw_dir:
        from robofast.morning_stamps import Region

        try:
            region = Region.parse(args.stamp_region)
        except ValueError as exc:
            ap.error(str(exc))
    rule = None
    if args.site_config:
        rule = NightRule.from_site(json.loads(Path(args.site_config).read_text()).get("site"))
    zone = ZoneInfo(args.log_timezone) if args.log_timezone else None
    inp = gather(
        args.night,
        args.data_root,
        plan_records=args.plan_record,
        logs=args.log,
        history=args.history or args.out,
        night_rule=rule,
        log_zone=zone,
        weather=args.weather,
    )
    if args.throughput:
        from robofast import throughput

        tcfg = throughput.ThroughputConfig.load(args.throughput)
        upd = throughput.update(tcfg, args.night, args.data_root)
        inp.throughput = throughput.report_section(upd.result, args.night)
    rep = build_report(inp)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    pngs: list[Path] = []
    if not args.no_plots:
        rep["plots"], pngs = _plots(
            inp,
            out,
            args.weather_config,
            raw_dir=args.raw_dir,
            stamp_region=region,
            stamp_max=args.stamp_max,
        )
    md = render_markdown(rep)
    (out / f"report-{args.night}.md").write_text(md)
    print(out / f"report-{args.night}.md")
    rc = 0
    if args.notifier:
        subject = f"robofast {args.night}: " + ("all good" if rep["qa"]["ok"] else "needs a look")
        outcome = asyncio.run(
            notify(
                md,
                subject,
                args.notifier,
                "info" if rep["qa"]["ok"] else "warning",
                attachments=pngs,
            )
        )
        rep["sent"] = {"time": datetime.now(UTC).isoformat(), "subject": subject, "sinks": outcome}
        if "sent" not in outcome.values():
            log.error("report %s was not sent through any sink", args.night)
            rc = 1
    (out / f"report-{args.night}.json").write_text(json.dumps(rep, indent=1, default=str))
    return rc


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
