"""The morning report's plots (docs/morning_report.md, "Plots"): PNGs
written next to the report and attached to its email.

* ``weather-<night>.png``: the site's weather, once (it is a property of
  the site, not of an enclosure), from the telemetry recorder's weather
  lines (``weather-<night>.jsonl``, docs/telemetry.md): rain, pressure, wind
  gust, wind, wind direction, humidity, dew point, temperature, sky
  temperatures, the all-sky clear fraction and the Sun's altitude, as the
  legacy weather plot had them. The weather bridge's close limits are
  shaded red, its open limits drawn as dashed lines (from
  ``--weather-config``, the bridge's own config, dynamic limits included;
  without it, from the limits its reasons quote). The Sun above -12 deg is
  shaded yellow, every enclosure closed grey. What differs per enclosure is
  drawn per enclosure: a "requests" panel with a row each (its sequencer
  waiting for a lease, the lease held, the roof open, and the open and
  close commands as markers), the verdict panel's supervisor verdict (one
  line each, beside the bridge's), and the supervisor's decisions as
  vertical lines in the enclosure's line style: opened (green), closed
  (black), closed for the weather (red), unsafe (thin red).
* ``timeline-<night>.png``: one row per telescope, what it did through the
  night from the sequencer's timeline events (slewing to a sky target,
  acquiring, autofocus, guiding, exposing, calibration, manual) and, while
  it did nothing, why (shutter lockout, operator hold, error backoff,
  waiting for a lease, dropped, enclosure closed, done, idle;
  :func:`telescope_states`), under a strip showing its enclosure open or
  closed; then a row for the spectrograph (its calibrations and spectra).
  After a sequencer's last event its telescopes are "unknown".

matplotlib (the ``plots`` extra) is imported here only, with the Agg
backend; :mod:`robofast.morning` skips the plots without it.
"""

from __future__ import annotations

import io
import itertools
import math
import re
import statistics
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt

from robofast.morning import _Inputs, _to_utc, enclosure_of

__all__ = ["timeline_figure", "weather_figure", "write_plots"]

#: Categorical series colors, in fixed order.
COLORS = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2")
CLOSE_SHADE = "#ec4647"
SUN_SHADE = "#fbb315"
CLOSED_SHADE = "#9c9c9c"
#: The Sun above this (deg): shaded (twilight, legacy's -12).
SUN_LIMIT = -12.0
#: (title, unit, the fields it shows, in any source that has them).
PANELS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("rain", "", ("rain_intensity", "hail_intensity", "rain_wxt_rate", "wxt510Rain_rate")),
    ("pressure", "", ("pressure", "barometer")),
    ("wind gust", "", ("wind_gust", "windGustSpeed")),
    ("wind", "", ("wind", "windSpeed")),
    ("wind direction", "deg", ("wind_direction", "windDirectionDegrees")),
    ("humidity", "%", ("humidity", "outsideHumidity")),
    ("dew point", "C", ("dewpoint", "outsideDewPt")),
    ("temperature", "C", ("temperature", "outsideTemp")),
    # Plus each sensor the bridge's reasons or dynamic limits name as a
    # sky sensor (``sky(<sensor>)=...``; site sensors are not named here).
    ("sky temperature", "C", ("sky", "boltwood")),
    ("all-sky clear", "", ("clear",)),
    ("Sun altitude", "deg", ("altitude",)),
)
#: Each figure's size limit is ~300 kB; these keep it well under.
DPI = 90
PANEL_HEIGHT = 1.15
WIDTH = 11.0

#: A reason quoting a limit: ``sky(mearth)=-17.8 > -18 (open limit)``.
_REASON = re.compile(
    r"(?P<field>[\w.]+)(?:\((?P<member>\w+)\))?=(?P<value>\S+) (?P<op>[<>]) "
    r"(?P<limit>-?[\d.]+(?:e[-+]?\d+)?) \((?P<which>open|close) limit\)"
)

Limits = dict[tuple[str, str], dict[str, tuple[float | None, float | None]]]


# -- the data ------------------------------------------------------------------------------


def _bridge(line: dict[str, Any], enclosure: str) -> dict[str, Any] | None:
    encs = line.get("enc") or {}
    entry = encs.get(enclosure)
    for _ in range(4):
        b = (entry or {}).get("bridge")
        if isinstance(b, dict) and b.get("same_as"):
            entry = encs.get(b["same_as"])
        else:
            break
    b = (entry or {}).get("bridge")
    return b if isinstance(b, dict) and b.get("ok", True) else None


def _num(v: Any) -> float:
    return float(v) if isinstance(v, int | float) and math.isfinite(v) else math.nan


def weather_series(
    lines: list[dict[str, Any]], enclosure: str
) -> dict[tuple[str, str], tuple[list[datetime], list[float]]]:
    """(source, field) -> (times, values) of an enclosure's weather lines."""
    out: dict[tuple[str, str], tuple[list[datetime], list[float]]] = {}
    for line in lines:
        b = _bridge(line, enclosure)
        if b is None:
            continue
        for sname, src in (b.get("sources") or {}).items():
            for f, v in ((src or {}).get("values") or {}).items():
                ts, vs = out.setdefault((sname, f), ([], []))
                ts.append(line["_t"])
                vs.append(_num(v))
    return out


def limits_from_config(path: str | Path) -> tuple[Limits, dict[tuple[str, str], Any]]:
    """The weather bridge config's static limits and dynamic limits, per
    (source, field). A group's later members (a fallback when the first has
    no value) are left out: the first decides while it reads."""
    from robofast.weather_bridge import load_config, parse_config

    cfg = parse_config(load_config(path))
    static: Limits = {}
    dynamic: dict[tuple[str, str], Any] = {}
    for scfg, spec in cfg.sources:
        fallbacks = {f for members in spec.groups.values() for f in members[1:]}
        for f, lim in spec.limits.items():
            if f not in fallbacks:
                static[(scfg.name, f)] = {"open": tuple(lim.open), "close": tuple(lim.close)}
        for f, dyn in spec.dynamic_limits.items():
            dynamic[(scfg.name, f)] = dyn
    return static, dynamic


def limits_from_reasons(lines: list[dict[str, Any]], enclosure: str) -> Limits:
    """The limits the bridge's per-source reasons quote (the median of each):
    the fallback without its config. Only limits that were crossed appear."""
    seen: dict[tuple[str, str, str, int], list[float]] = defaultdict(list)
    for line in lines:
        b = _bridge(line, enclosure)
        for sname, src in ((b or {}).get("sources") or {}).items():
            for r in (src or {}).get("reasons") or []:
                for m in _REASON.finditer(str(r)):
                    f = m["member"] or m["field"]
                    side = 1 if m["op"] == ">" else 0
                    seen[(sname, f, m["which"], side)].append(float(m["limit"]))
    out: Limits = {}
    for (sname, f, which, side), vals in seen.items():
        lim = out.setdefault((sname, f), {"open": (None, None), "close": (None, None)})
        pair = list(lim[which])
        pair[side] = statistics.median(vals)
        lim[which] = (pair[0], pair[1])
    return out


def sky_sensors(
    lines: list[dict[str, Any]], enclosure: str, dynamic: dict[tuple[str, str], Any]
) -> set[str]:
    """The fields that are sky (cloud) sensors: those the bridge's reasons
    quote as ``sky(<field>)``, and those with a dynamic limit from a
    ``sky*`` field (a sky limit)."""
    out = {f for (_, f), dyn in dynamic.items() if str(dyn.field).startswith("sky")}
    for line in lines:
        b = _bridge(line, enclosure)
        for r in (b or {}).get("reasons") or []:
            out.update(re.findall(r"\bsky\((\w+)\)", str(r)))
    return out


def closed_spans(
    events: list[dict[str, Any]], enclosure: str, t0: datetime, t1: datetime
) -> list[tuple[datetime, datetime]]:
    """When the enclosure was not open, between t0 and t1 (closed until its
    first ``enclosure_open``)."""
    spans, closed_since = [], t0
    for e in events:
        if e["source"] != enclosure:
            continue
        t = _to_utc(e["t"])
        if e["what"] == "enclosure_open" and closed_since is not None:
            spans.append((closed_since, t))
            closed_since = None
        elif e["what"] == "enclosure_closed" and closed_since is None:
            closed_since = t
    if closed_since is not None:
        spans.append((closed_since, t1))
    return [(max(a, t0), min(b, t1)) for a, b in spans if b > t0 and a < t1]


def decisions(events: list[dict[str, Any]], enclosure: str) -> list[tuple[datetime, str]]:
    """The supervisor's decisions: (time, open | close | weather_close | unsafe)."""
    out = []
    weather = False
    for e in events:
        if e["source"] != enclosure:
            continue
        w, t = e["what"], _to_utc(e["t"])
        if w == "unsafe":
            weather = True
            out.append((t, "unsafe"))
        elif w == "enclosure_open":
            weather = False
            out.append((t, "open"))
        elif w == "enclosure_closed":
            out.append((t, "weather_close" if weather else "close"))
            weather = False
        elif w == "weather_safe":
            weather = False
    return out


def night_window(lines: list[dict[str, Any]], events: list[dict[str, Any]]) -> tuple[Any, Any]:
    """The plots' time span: an hour either side of the Sun below the
    horizon (from the weather lines), else the data's span."""
    dark = [
        line["_t"]
        for line in lines
        for b in [_first_bridge(line)]
        if b is not None
        and _num(((b.get("sources") or {}).get("sun") or {}).get("values", {}).get("altitude")) < 0
    ]
    if dark:
        return min(dark) - timedelta(hours=1), max(dark) + timedelta(hours=1)
    times = [line["_t"] for line in lines] + [_to_utc(e["t"]) for e in events]
    if not times:
        return None, None
    return min(times), max(times)


def _first_bridge(line: dict[str, Any]) -> dict[str, Any] | None:
    for name in line.get("enc") or {}:
        b = _bridge(line, name)
        if b is not None:
            return b
    return None


# -- drawing -------------------------------------------------------------------------------


def _style(ax: Any, title: str, unit: str) -> None:
    ax.set_ylabel(f"{title}\n({unit})" if unit else title, fontsize=8)
    ax.tick_params(labelsize=7)
    ax.grid(True, color="#e6e6e6", linewidth=0.6)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)


def _backdrop(ax: Any, closed: list[tuple[datetime, datetime]], sun: Any) -> None:
    for a, b in closed:
        ax.axvspan(a, b, color=CLOSED_SHADE, alpha=0.18, linewidth=0, zorder=0)
    if sun is not None:
        ts, alt = sun
        ax.fill_between(
            ts,
            0,
            1,
            where=[a > SUN_LIMIT for a in alt],
            transform=ax.get_xaxis_transform(),
            color=SUN_SHADE,
            alpha=0.18,
            linewidth=0,
            step="mid",
            zorder=0,
        )


def _marks(ax: Any, marks: list[tuple[datetime, str]], linestyle: str = "-") -> None:
    style = {
        "open": dict(color="#008a17", linewidth=1.0),
        "close": dict(color="#191919", linewidth=1.0),
        "weather_close": dict(color=CLOSE_SHADE, linewidth=1.4),
        "unsafe": dict(color=CLOSE_SHADE, linewidth=0.6),
    }
    for t, kind in marks:
        ax.axvline(t, zorder=3, linestyle=linestyle, **style[kind])


def _ylim(values: list[float], extra: list[float]) -> tuple[float, float]:
    vals = [v for v in values if math.isfinite(v)]
    lo, hi = (min(vals), max(vals)) if vals else (0.0, 1.0)
    if hi - lo < 1e-6:  # flat (no rain all night): a readable axis around it
        lo, hi = lo - 0.5, hi + 0.5
    span = hi - lo
    for x in extra:  # a limit near the data widens the axis to show it
        if lo - span <= x <= hi + span:
            lo, hi = min(lo, x), max(hi, x)
    pad = 0.08 * max(hi - lo, 1e-3)
    return lo - pad, hi + pad


def _draw_limits(
    ax: Any,
    keys: list[tuple[str, str]],
    static: Limits,
    dynamic: dict[tuple[str, str], Any],
    series: dict[tuple[str, str], tuple[list[datetime], list[float]]],
    values: list[float],
) -> None:
    lims = {k: dict(static[k]) for k in keys if k in static}
    for k, lim in lims.items():  # a dynamic limit replaces its side of the static one
        dyn = dynamic.get(k)
        if dyn is not None:
            i = 1 if dyn.side == "high" else 0
            for which, pair in lim.items():
                lim[which] = (None, pair[1]) if i == 0 else (pair[0], None)
    flat = [x for lim in lims.values() for pair in lim.values() for x in pair if x is not None]
    dyn_lines = []
    for k in keys:
        dyn = dynamic.get(k)
        if dyn is None:
            continue
        src = series.get((k[0], dyn.field)) or next(
            (v for (s, f), v in series.items() if f == dyn.field), None
        )
        if src is None:
            continue
        ts, base = src
        ok = [
            math.isfinite(v)
            and (dyn.range[0] is None or v >= dyn.range[0])
            and (dyn.range[1] is None or v <= dyn.range[1])
            for v in base
        ]
        op = [v + dyn.open_offset if o else math.nan for v, o in zip(base, ok, strict=True)]
        cl = [v + dyn.close_offset if o else math.nan for v, o in zip(base, ok, strict=True)]
        dyn_lines.append((ts, op, cl, dyn.side))
        flat += [x for x in op + cl if math.isfinite(x)]
    lo, hi = _ylim(values, flat)
    ax.set_ylim(lo, hi)
    drawn: set[tuple[str, float]] = set()
    for lim in lims.values():
        clo, chi = lim["close"]
        if chi is not None and chi < hi and ("hi", chi) not in drawn:
            ax.axhspan(max(chi, lo), hi, color=CLOSE_SHADE, alpha=0.15, linewidth=0, zorder=1)
            drawn.add(("hi", chi))
        if clo is not None and clo > lo and ("lo", clo) not in drawn:
            ax.axhspan(lo, min(clo, hi), color=CLOSE_SHADE, alpha=0.15, linewidth=0, zorder=1)
            drawn.add(("lo", clo))
        for x in lim["open"]:
            if x is not None and lo < x < hi and ("open", x) not in drawn:
                ax.axhline(x, color=CLOSE_SHADE, linewidth=0.9, linestyle="--", zorder=2)
                drawn.add(("open", x))
    for ts, op, cl, side in dyn_lines:
        edge = hi if side == "high" else lo
        ax.fill_between(
            ts, cl, edge, color=CLOSE_SHADE, alpha=0.15, linewidth=0, step="post", zorder=1
        )
        ax.step(ts, op, where="post", color=CLOSE_SHADE, linewidth=0.9, linestyle="--", zorder=2)


def _site_bridge_enclosure(lines: list[dict[str, Any]], enclosures: list[str]) -> str | None:
    """The enclosure whose bridge entry the site's weather is read from:
    the first with data (the others' are usually ``same_as`` it)."""
    for enc in enclosures:
        if weather_series(lines, enc):
            return enc
    return None


def enclosure_requests(
    events: list[dict[str, Any]], enclosure: str, t0: datetime, t1: datetime
) -> dict[str, Any]:
    """What one enclosure was asked and did: ``wanted`` (its sequencer
    waiting for a lease: ``lease_waiting``, back to when the wait began),
    ``lease`` (granted to released or revoked), ``open`` (opened to closed)
    spans, and its ``commands`` (time, ``open`` | ``close`` |
    ``weather_close``)."""
    wanted, lease = [], []
    granted: datetime | None = None
    commands = []
    weather = False
    for e in events:
        src, w, t = e["source"].split("/")[0], e["what"], _to_utc(e["t"])
        d = e["detail"] if isinstance(e["detail"], dict) else {}
        if src == f"{enclosure}-sequencer" and w == "lease_waiting":
            s = d.get("seconds")
            a = t - timedelta(seconds=float(s)) if isinstance(s, int | float) else t
            wanted.append((a, t + timedelta(seconds=_REPEAT_GRACE)))
        if src != enclosure:
            continue
        if w == "unsafe":
            weather = True
        elif w == "weather_safe":
            weather = False
        elif w == "lease_granted":
            granted = t
            if wanted and wanted[-1][0] <= t < wanted[-1][1]:
                wanted[-1] = (wanted[-1][0], t)
        elif w in ("lease_released", "lease_revoked") and granted is not None:
            lease.append((granted, t))
            granted = None
        elif w == "open_commanded":
            commands.append((t, "open"))
        elif w == "close_commanded":
            commands.append((t, "weather_close" if weather else "close"))
            weather = False
    if granted is not None:
        lease.append((granted, t1))
    clip = [(max(a, t0), min(b, t1)) for a, b in _union(wanted) if b > t0 and a < t1]
    return {
        "wanted": clip,
        "lease": [(max(a, t0), min(b, t1)) for a, b in lease if b > t0 and a < t1],
        "open": _complement(closed_spans(events, enclosure, t0, t1), t0, t1),
        "commands": [(t, k) for t, k in commands if t0 <= t <= t1],
    }


#: Each enclosure's line style for its decisions (vertical lines).
_ENC_STYLES = ("-", "--", ":", "-.")


def weather_figure(
    lines: list[dict[str, Any]],
    enclosures: str | list[str],
    events: list[dict[str, Any]],
    path: str | Path,
    *,
    static: Limits | None = None,
    dynamic: dict[tuple[str, str], Any] | None = None,
    window: tuple[Any, Any] | None = None,
    title: str = "",
) -> Path | None:
    """The site's weather plot (module doc) to ``path``: the weather once
    (it is the site's), each enclosure's requests, roof and verdict as its
    own series; None without weather data."""
    encs = [enclosures] if isinstance(enclosures, str) else list(enclosures)
    src_enc = _site_bridge_enclosure(lines, encs)
    if src_enc is None:
        return None
    series = weather_series(lines, src_enc)
    if static is None:
        static, dynamic = limits_from_reasons(lines, src_enc), {}
    dynamic = dynamic or {}
    t0, t1 = window if window and window[0] is not None else night_window(lines, events)
    panels = []
    sky = sky_sensors(lines, src_enc, dynamic)
    for name, unit, fields in PANELS:
        if name == "sky temperature":
            fields = (*fields, *sorted(sky - set(fields)))
        keys = [k for k in series if k[1] in fields]
        keys.sort(key=lambda k: (fields.index(k[1]), k[0]))
        if keys and any(math.isfinite(v) for k in keys for v in series[k][1]):
            panels.append((name, unit, keys))
    sun_key = next((k for k in series if k[1] == "altitude"), None)
    sun = series[sun_key] if sun_key else None
    # Grey: every enclosure closed (the site shut); each one's own roof is
    # in the requests panel.
    closed = [closed_spans(events, enc, t0, t1) for enc in encs]
    site_closed = closed[0]
    for other in closed[1:]:
        site_closed = [
            (max(a, c), min(b, d))
            for a, b in site_closed
            for c, d in other
            if min(b, d) > max(a, c)
        ]
    marks = {enc: [(t, k) for t, k in decisions(events, enc) if t0 <= t <= t1] for enc in encs}
    requests = {enc: enclosure_requests(events, enc, t0, t1) for enc in encs}

    def backdrop_and_marks(ax: Any) -> None:
        _backdrop(ax, site_closed, sun)
        for i, enc in enumerate(encs):
            _marks(ax, marks[enc], linestyle=_ENC_STYLES[i % len(_ENC_STYLES)])

    n = len(panels) + 2
    heights = [1.0] * len(panels) + [0.45 + 0.3 * len(encs), 1.0]
    fig, axes = plt.subplots(
        n,
        1,
        figsize=(WIDTH, PANEL_HEIGHT * sum(heights) + 1.1),
        sharex=True,
        layout="constrained",
        gridspec_kw={"height_ratios": heights},
    )
    for ax, (name, unit, keys) in zip(axes, panels, strict=False):
        values = []
        for i, k in enumerate(keys):
            ts, vs = series[k]
            ax.plot(ts, vs, color=COLORS[i % len(COLORS)], linewidth=1.0, label=f"{k[0]}.{k[1]}")
            values += [v for t, v in zip(ts, vs, strict=True) if t0 <= t <= t1]
        _draw_limits(ax, keys, static, dynamic, series, values)
        backdrop_and_marks(ax)
        _style(ax, name, unit)
        if len(keys) > 1:
            ax.legend(fontsize=6, loc="upper left", ncols=min(len(keys), 4), frameon=False)
    # Each enclosure's requests: a row each (lease wanted, held, roof open).
    ax = axes[-2]
    for i, enc in enumerate(encs):
        r = requests[enc]
        for key, y, h, color in (
            ("wanted", 0.22, 0.14, "#b9b4e6"),
            ("lease", 0.0, 0.14, COLORS[0]),
            ("open", -0.22, 0.14, "#008a17"),
        ):
            bars = [
                (mdates.date2num(a), mdates.date2num(b) - mdates.date2num(a)) for a, b in r[key]
            ]
            ax.broken_barh(bars, (i + y - h / 2, h), facecolors=color, linewidth=0)
        for t, kind in r["commands"]:
            mk, c = {"open": ("^", "#008a17"), "close": ("v", "#191919")}.get(
                kind, ("v", CLOSE_SHADE)
            )
            ax.plot([t], [i - 0.42], marker=mk, color=c, markersize=6, linestyle="none")
    ax.set_ylim(len(encs) - 0.45, -1.15)
    ax.set_yticks(range(len(encs)), encs)
    handles = [plt.Rectangle((0, 0), 1, 1, color=c) for c in ("#b9b4e6", COLORS[0], "#008a17")]
    handles += [
        plt.Line2D([], [], marker=m, color=c, linestyle="none")
        for m, c in (("^", "#008a17"), ("v", "#191919"), ("v", CLOSE_SHADE))
    ]
    ax.legend(
        handles,
        [
            "lease wanted",
            "lease held",
            "roof open",
            "open commanded",
            "close commanded",
            "closed for weather",
        ],
        fontsize=6,
        loc="upper left",
        ncols=6,
        frameon=False,
    )
    backdrop_and_marks(ax)
    _style(ax, "requests", "")
    # The verdicts: the bridge's (the site's) and each supervisor's.
    ax = axes[-1]
    ts = [line["_t"] for line in lines]
    if ts:
        ax.step(ts, [_num(float((_bridge(x, src_enc) or {}).get("safe") is True)) for x in lines],
                where="post", color=COLORS[1], linewidth=1.2, label="bridge safe")  # fmt: skip
        for i, enc in enumerate(encs):
            off = 0.05 * (i + 1)
            ax.step(
                ts,
                [
                    _num(float(((x.get("enc") or {}).get(enc) or {}).get("safe") is True)) + off
                    for x in lines
                ],
                where="post",
                color=COLORS[(2 * i) % len(COLORS)],
                linewidth=1.0,
                linestyle=_ENC_STYLES[i % len(_ENC_STYLES)],
                label=f"{enc} supervisor safe",
            )
    ax.set_ylim(-0.2, 1.3)
    ax.set_yticks([0, 1], ["unsafe", "safe"])
    ax.legend(fontsize=6, loc="center left", ncols=len(encs) + 1, frameon=False)
    backdrop_and_marks(ax)
    _style(ax, "verdict", "")
    _time_axis(ax, t0, t1)
    styles = ", ".join(
        f"{enc} {('solid', 'dashed', 'dotted', 'dash-dot')[i % 4]}" for i, enc in enumerate(encs)
    )
    fig.suptitle(
        (title or "weather")
        + "\nred: close limit (shaded), open limit (dashed); grey: every enclosure closed;"
        " yellow: Sun > -12\nlines: opened (green), closed (black), closed for weather (red),"
        f" unsafe (thin red); {styles}",
        fontsize=8,
    )
    return _save(fig, path)


#: The telescope states, in legend order: (color, hatch). The first group is
#: what the telescope did; the second why it did nothing (the highest of
#: :data:`IDLE_WHY` that held), from the events that say so.
STATES: dict[str, tuple[str, str]] = {
    "slewing": (COLORS[6], ""),
    "acquiring": (COLORS[3], ""),
    "autofocus": (COLORS[4], ""),
    "guiding": (COLORS[0], ""),
    "exposing": (COLORS[2], ""),
    "calibration": (COLORS[1], ""),
    "manual": (COLORS[5], ""),
    "shutter lockout": (CLOSE_SHADE, "xx"),
    "operator hold": ("#8f8f8f", "//"),
    "error backoff": ("#a0522d", ""),
    "waiting for lease": ("#b9b4e6", ""),
    "dropped": ("#4a4a4a", ""),
    "enclosure closed": ("#a9a9a9", ""),
    "done": ("#e3e3e3", ""),
    "idle": ("#cfcfcf", ""),
    "unknown": ("#ffffff", "..."),
}
#: Why a telescope did nothing, most binding first.
IDLE_WHY = (
    "gave up",
    "sitting out",
    "shutter lockout",
    "operator hold",
    "error backoff",
    "waiting for lease",
    "camera disabled",
    "enclosure closed",
)
#: How each reason is drawn.
_WHY_STATE = {"gave up": "dropped", "sitting out": "dropped", "camera disabled": "dropped"}
#: The states a telescope is busy in (they win over every idle reason).
BUSY = frozenset({"slewing", "acquiring", "guiding", "exposing", "calibration", "manual"})
#: The enclosure strip over each telescope's row.
STRIP_OPEN, STRIP_CLOSED = "#8fd19e", "#6f6f6f"
#: Targets that are calibrations, not the sky: the spectrograph's (the
#: telescope parked, the sequencer's lane busy) and the cameras' own.
_CAL_TARGET = re.compile(
    r"^(spectrograph calibration|bias|zero|dark\d*|(sky|dome|twilight)?flats?\w*|thar\w*)$",
    re.IGNORECASE,
)
#: A supervisor alarm that keeps the roof shut for a while.
_LOCKOUT = re.compile(r"no reopen for (?P<s>\d+(?:\.\d+)?) s")
#: Hold actions that hold a telescope, and those that let it go.
_HOLDING, _LETTING_GO = ("pause", "park", "manual", "carried_over"), ("resume", "release")
#: The span a repeated "still waiting" event covers past itself (s): they
#: come every 30-60 s while it lasts.
_REPEAT_GRACE = 90.0


def is_calibration(target: Any) -> bool:
    """Whether a ``target_start``'s target is a calibration, not the sky."""
    return isinstance(target, str) and bool(_CAL_TARGET.match(target.strip()))


def _union(spans: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    out: list[tuple[datetime, datetime]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _seq_events(events: list[dict[str, Any]]) -> tuple[dict[str, str], dict[str, set[str]]]:
    """telescope -> its sequencer (source), and sequencer -> its telescopes."""
    seq_of: dict[str, str] = {}
    tels_of: dict[str, set[str]] = defaultdict(set)
    for e in events:
        src = e["source"].split("/")[0]
        if not src.endswith("-sequencer"):
            continue
        d = e["detail"] if isinstance(e["detail"], dict) else {}
        names = [d["telescope"]] if isinstance(d.get("telescope"), str) else []
        if isinstance(d.get("telescopes"), list):
            names += [t for t in d["telescopes"] if isinstance(t, str)]
        for tel in names:
            seq_of.setdefault(tel, src)
            tels_of[src].add(tel)
    return seq_of, tels_of


def idle_reasons(
    events: list[dict[str, Any]], t0: datetime, t1: datetime
) -> dict[str, dict[str, list[tuple[datetime, datetime]]]]:
    """telescope -> reason (:data:`IDLE_WHY`) -> the spans it held, from:
    operator holds (the hold console's lines, or a ``preempt_requested``
    naming one), a supervisor's "no reopen for N s" alarm (until then or its
    enclosure opens), ``telescope_backoff``, ``lease_waiting``,
    ``giving_up`` and ``camera_disabled`` (for the rest of the night),
    ``sitting_out`` (until ``rejoined``), and the telescope's enclosure
    closed (the supervisor's events)."""
    seq_of, tels_of = _seq_events(events)
    out: dict[str, dict[str, list[tuple[datetime, datetime]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    held: dict[str, datetime] = {}
    sitting: dict[str, datetime] = {}
    for e in events:
        d = e["detail"] if isinstance(e["detail"], dict) else {}
        w, t, src = e["what"], _to_utc(e["t"]), e["source"].split("/")[0]
        action, tels = None, []
        if w == "operator_hold":
            action, tels = d.get("action"), d.get("telescopes") or []
        elif w == "preempt_requested" and isinstance(d.get("telescope"), str):
            m = re.match(r"operator (\w+):", str(d.get("reason", "")))
            if m:
                action, tels = m[1], [d["telescope"]]
        for tel in tels:
            if action in _HOLDING:
                held.setdefault(tel, t)
            elif action in _LETTING_GO and tel in held:
                out[tel]["operator hold"].append((held.pop(tel), t))
        tel = d.get("telescope")
        if w == "telescope_backoff" and isinstance(tel, str):
            s = d.get("seconds")
            if isinstance(s, int | float):
                out[tel]["error backoff"].append((t, t + timedelta(seconds=float(s))))
        elif w == "giving_up" and isinstance(tel, str):
            out[tel]["gave up"].append((t, t1))
        elif w == "sitting_out" and isinstance(tel, str):
            sitting.setdefault(tel, t)
        elif w == "rejoined" and isinstance(tel, str) and tel in sitting:
            out[tel]["sitting out"].append((sitting.pop(tel), t))
        elif w == "camera_disabled" and isinstance(tel, str):
            out[tel]["camera disabled"].append((t, t1))
        elif w == "night_state_restored" and isinstance(tel, str):
            if d.get("gave_up"):
                out[tel]["gave up"].append((t, t1))
            if d.get("sitting_out"):
                sitting.setdefault(tel, t)
            if d.get("camera_disabled"):
                out[tel]["camera disabled"].append((t, t1))
        elif w == "lease_waiting" and src.endswith("-sequencer"):
            s = d.get("seconds")
            a = t - timedelta(seconds=float(s)) if isinstance(s, int | float) else t
            for x in d.get("telescopes") or tels_of.get(src, ()):
                out[x]["waiting for lease"].append((a, t + timedelta(seconds=_REPEAT_GRACE)))
        elif w == "alarm" and not src.endswith("-sequencer"):
            m = _LOCKOUT.search(str(d.get("msg", "")))
            if m:
                end = t + timedelta(seconds=float(m["s"]))
                opened = next(
                    (
                        _to_utc(o["t"])
                        for o in events
                        if o["what"] == "enclosure_open"
                        and enclosure_of(o["source"]) == src
                        and t < _to_utc(o["t"]) < end
                    ),
                    end,
                )
                for x in tels_of.get(f"{src}-sequencer", ()):
                    out[x]["shutter lockout"].append((t, opened))
        if w == "lease_granted" or w == "lease_request_withdrawn":
            # The wait is over (granted, or nothing left to wait for).
            for x in tels_of.get(f"{enclosure_of(src)}-sequencer", ()):
                spans = out[x]["waiting for lease"]
                if spans and spans[-1][0] <= t < spans[-1][1]:
                    spans[-1] = (spans[-1][0], t)
    for tel, a in held.items():
        out[tel]["operator hold"].append((a, t1))
    for tel, a in sitting.items():
        out[tel]["sitting out"].append((a, t1))
    for tel, seq in seq_of.items():
        out[tel]["enclosure closed"] += closed_spans(events, enclosure_of(seq), t0, t1)
    return {tel: {k: _union(v) for k, v in r.items()} for tel, r in out.items()}


def _activity(
    events: list[dict[str, Any]],
) -> tuple[dict[str, list[tuple[datetime, str]]], list[tuple[str, datetime, datetime]]]:
    """Each telescope's (time, state) changes of what it did (busy, idle or
    done), and its FAU autofocus runs (telescope, start, end)."""
    _, tels_of = _seq_events(events)
    changes: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    state: dict[str, str] = {}
    guiding: dict[str, bool] = defaultdict(bool)
    focus: list[tuple[str, datetime, datetime]] = []

    def enter(tel: str, t: datetime, s: str) -> None:
        if state.get(tel) != s:
            state[tel] = s
            changes[tel].append((t, s))

    for e in events:
        src = e["source"].split("/")[0]
        if not src.endswith("-sequencer"):
            continue
        d = e["detail"] if isinstance(e["detail"], dict) else {}
        w, t = e["what"], _to_utc(e["t"])
        tel = d.get("telescope")
        if not isinstance(tel, str):
            if w in ("startup_cleanup_start", "cleanup_start", "night_state"):
                for x in tels_of.get(src, ()):
                    guiding[x] = False
                    enter(x, t, "idle")
            elif w == "plan_exhausted":
                for x in tels_of.get(src, ()):
                    if state.get(x) not in BUSY:
                        enter(x, t, "done")
            continue
        cur = state.get(tel)
        if w == "target_start":
            guiding[tel] = False
            target = d.get("target")
            if isinstance(target, str) and target.startswith("manual-"):
                enter(tel, t, "manual")
            elif is_calibration(target):
                enter(tel, t, "calibration")
            else:
                enter(tel, t, "slewing")
        elif w == "manual_start":
            enter(tel, t, "manual")
        elif w == "manual_end":
            enter(tel, t, "idle")
        elif w == "spectrograph_calibration_started":
            enter(tel, t, "calibration")
        elif w == "spectrograph_calibration_done":
            enter(tel, t, "idle")
        elif cur in ("manual", "calibration"):
            # A manual session's or a calibration's own exposures and stops
            # are part of it; what ends it is said above, or a failure.
            if w in ("observation_failed", "observation_unsupported", "telescope_error",
                     "giving_up", "telescope_done") or (
                w == "guiding_stopped" and d.get("why") == "cleanup"
            ):  # fmt: skip
                enter(tel, t, "done" if w == "telescope_done" else "idle")
        elif w == "on_target":
            if cur == "slewing":
                enter(tel, t, "acquiring")
        elif w == "guiding":
            guiding[tel] = True
            enter(tel, t, "guiding")
        elif w in ("spectrum_started", "spectrum_joined", "exposure_started"):
            enter(tel, t, "exposing")
        elif w in ("spectrum_done", "exposure_complete", "spectrum_dropped"):
            enter(tel, t, "guiding" if guiding[tel] else "idle")
        elif w == "telescope_done":
            guiding[tel] = False
            enter(tel, t, "done")
        elif w in (
            "guiding_stopped",
            "observation_failed",
            "observation_unsupported",
            "acquisition_failed",
            "telescope_idle",
            "telescope_error",
            "giving_up",
        ):
            if w != "telescope_idle":
                guiding[tel] = False
            if w != "guiding_stopped" or cur != "exposing":
                enter(tel, t, "idle")
        if w in ("fau_autofocus", "fau_autofocus_failed"):
            wall = d.get("wall")
            if isinstance(wall, int | float) and wall > 0:
                focus.append((tel, t - timedelta(seconds=float(wall)), t))
    return dict(changes), focus


def _last_seen(events: list[dict[str, Any]]) -> dict[str, datetime]:
    """Each sequencer's last event: its log says nothing after it."""
    out: dict[str, datetime] = {}
    for e in events:
        src = e["source"].split("/")[0]
        if src.endswith("-sequencer"):
            out[src] = max(out.get(src, _to_utc(e["t"])), _to_utc(e["t"]))
    return out


def telescope_states(
    events: list[dict[str, Any]], t1: datetime, t0: datetime | None = None
) -> dict[str, list[tuple[datetime, datetime, str]]]:
    """Each telescope's (start, end, state) spans (:data:`STATES`), from
    ``t0`` (default: its first event) to ``t1``.

    What it did comes from the sequencer's events: slewing only for a sky
    target, from ``target_start`` to ``on_target`` (or a failure);
    calibration for a calibration target (the spectrograph's or the
    camera's); manual for an operator's session. While it did nothing, the
    most binding reason that held (:data:`IDLE_WHY`, :func:`idle_reasons`)
    says why. After its sequencer's last event nothing is known: unknown,
    never the last state drawn on to the edge. Autofocus runs are extra
    spans over the rest."""
    times = [_to_utc(e["t"]) for e in events]
    if t0 is None:
        t0 = min(times) if times else t1
    changes, focus = _activity(events)
    why = idle_reasons(events, t0, t1)
    seq_of, _ = _seq_events(events)
    seen = _last_seen(events)
    spans: dict[str, list[tuple[datetime, datetime, str]]] = {}
    for tel, ch in changes.items():
        end = min(t1, seen.get(seq_of.get(tel, ""), t1))
        reasons = why.get(tel, {})
        cuts = {t0, end, *(t for t, _ in ch if t0 < t < end)}
        for spans_ in reasons.values():
            for a, b in spans_:
                cuts.update(x for x in (a, b) if t0 < x < end)
        edges = sorted(cuts)
        out: list[tuple[datetime, datetime, str]] = []
        i, cur = 0, "unknown"
        for a, b in itertools.pairwise(edges):
            while i < len(ch) and ch[i][0] <= a:
                cur = ch[i][1]
                i += 1
            s = cur
            if s not in BUSY:
                held = next(
                    (r for r in IDLE_WHY if any(x <= a < y for x, y in reasons.get(r, ()))),
                    None,
                )
                if held is not None:
                    s = _WHY_STATE.get(held, held)
            if out and out[-1][2] == s and out[-1][1] == a:
                out[-1] = (out[-1][0], b, s)
            else:
                out.append((a, b, s))
        if end < t1:
            out.append((end, t1, "unknown"))
        spans[tel] = out
    for tel, a, b in focus:
        spans.setdefault(tel, []).append((a, b, "autofocus"))
    return spans


def spectrograph_states(
    events: list[dict[str, Any]], t1: datetime
) -> list[tuple[datetime, datetime, str]]:
    """The spectrograph's (start, end, state) spans: ``calibration``
    (``spectrograph_calibration_started`` to its ``_done``) and
    ``exposing`` (a spectrum's start to its end); each ends at the next
    thing it did, or the last sequencer event (then unknown)."""
    out: list[tuple[datetime, datetime, str]] = []
    cur: tuple[datetime, str, Any] | None = None
    last = max(_last_seen(events).values(), default=t1)

    def end(t: datetime) -> None:
        nonlocal cur
        if cur is not None and t > cur[0]:
            out.append((cur[0], t, cur[1]))
        cur = None

    for e in events:
        if not e["source"].split("/")[0].endswith("-sequencer"):
            continue
        d = e["detail"] if isinstance(e["detail"], dict) else {}
        w, t = e["what"], _to_utc(e["t"])
        if w == "spectrograph_calibration_started":
            end(t)
            cur = (t, "calibration", d.get("job"))
        elif w == "spectrum_started":
            end(t)
            cur = (t, "exposing", d.get("spectrum"))
        elif w in ("spectrograph_calibration_done", "spectrograph_aborted", "spectrograph_error"):
            end(t)
        elif w == "spectrum_done" and cur is not None and cur[1] == "exposing":
            end(t)
        elif w == "observation_failed" and cur is not None and cur[1] == "exposing":
            if str(cur[2] or "").split("@")[0] in str(d.get("error", "")):
                end(t)
    if cur is not None:
        end(min(last, t1))
        if last < t1:
            out.append((last, t1, "unknown"))
    return out


def timeline_figure(
    events: list[dict[str, Any]],
    path: str | Path,
    *,
    window: tuple[Any, Any] | None = None,
    title: str = "",
) -> Path | None:
    """The telescopes' night (module doc) to ``path``; None without any
    telescope events."""
    times = [_to_utc(e["t"]) for e in events]
    if not times:
        return None
    t0, t1 = window if window and window[0] is not None else (min(times), max(times))
    spans = telescope_states(events, t1, t0)
    tels = sorted(spans)
    if not tels:
        return None
    seq_of, _ = _seq_events(events)
    spec = spectrograph_states(events, t1)
    rows = [*tels, *(["spectrograph"] if spec else [])]
    fig, ax = plt.subplots(figsize=(WIDTH, 0.62 * len(rows) + 2.0), layout="constrained")

    def bars(i: int, items: list[tuple[datetime, datetime, str]], y: float, h: float) -> None:
        by_state: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for a, b, state in items:
            a, b = max(a, t0), min(b, t1)
            if b > a:
                by_state[state].append(
                    (mdates.date2num(a), mdates.date2num(b) - mdates.date2num(a))
                )
        for state, bs in by_state.items():
            color, hatch = STATES[state]
            hh = h if state != "autofocus" else h + 0.16
            ax.broken_barh(bs, (i + y - hh / 2, hh), facecolors=color, hatch=hatch or None,
                           edgecolor="#6f6f6f" if hatch else color, linewidth=0)  # fmt: skip

    for i, tel in enumerate(tels):
        # The enclosure, as a strip above the row: open green, closed grey.
        enc = enclosure_of(seq_of.get(tel, ""))
        closed = closed_spans(events, enc, t0, t1)
        opened = _complement(closed, t0, t1)
        for spans_, color in ((closed, STRIP_CLOSED), (opened, STRIP_OPEN)):
            ax.broken_barh(
                [(mdates.date2num(a), mdates.date2num(b) - mdates.date2num(a)) for a, b in spans_],
                (i - 0.44, 0.1),
                facecolors=color,
                linewidth=0,
            )
        bars(i, spans[tel], 0.08, 0.5)
    if spec:
        bars(len(tels), spec, 0.08, 0.5)
    ax.set_yticks(range(len(rows)), rows)
    ax.set_ylim(-0.6, len(rows) - 0.3)
    ax.invert_yaxis()
    shown = {s for sp in [*spans.values(), spec] for _, _, s in sp}
    names = [s for s in STATES if s in shown or s in BUSY]
    handles = [
        plt.Rectangle(
            (0, 0),
            1,
            1,
            facecolor=STATES[s][0],
            hatch=STATES[s][1] or None,
            edgecolor="#6f6f6f" if STATES[s][1] else STATES[s][0],
        )
        for s in names
    ]
    handles += [plt.Rectangle((0, 0), 1, 1, color=c) for c in (STRIP_OPEN, STRIP_CLOSED)]
    names += ["enclosure open (strip)", "enclosure closed (strip)"]
    ax.legend(handles, names, fontsize=7, ncols=6, frameon=False,
              loc="upper center", bbox_to_anchor=(0.5, -0.22))  # fmt: skip
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.tick_params(labelsize=8)
    _time_axis(ax, t0, t1)
    ax.set_title(
        (title or "telescopes")
        + "\nwhat each telescope did; when idle, why (the most binding reason logged);"
        " spectrograph: its calibrations and spectra",
        fontsize=9,
    )
    return _save(fig, path)


def _complement(
    spans: list[tuple[datetime, datetime]], t0: datetime, t1: datetime
) -> list[tuple[datetime, datetime]]:
    out, at = [], t0
    for a, b in sorted(spans):
        if a > at:
            out.append((at, a))
        at = max(at, b)
    if at < t1:
        out.append((at, t1))
    return out


def _time_axis(ax: Any, t0: datetime, t1: datetime) -> None:
    ax.set_xlim(t0, t1)
    ax.xaxis.set_major_locator(mdates.HourLocator(interval=1, tz=UTC))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H", tz=UTC))
    ax.set_xlabel("UTC (hour)", fontsize=8)


def _save(fig: Any, path: str | Path) -> Path:
    """Save as a palette PNG (Pillow, a matplotlib dependency): a third
    of the size of full color, for the email."""
    from PIL import Image

    path = Path(path)
    buf = io.BytesIO()
    fig.savefig(buf, dpi=DPI, format="png")
    plt.close(fig)
    buf.seek(0)
    with Image.open(buf) as im:
        im.convert("RGB").quantize(colors=128).save(path, optimize=True)
    return path


def write_plots(inp: _Inputs, out: str | Path, *, weather_config: str | None = None) -> list[Path]:
    """Every plot of the night (module doc) into ``out``; the files written."""
    out = Path(out)
    events = [{**e, "t": _to_utc(e["t"])} for e in inp.events]
    window = night_window(inp.weather, events)
    static = dynamic = None
    if weather_config:
        static, dynamic = limits_from_config(weather_config)
    files = []
    encs = sorted({n for line in inp.weather for n in (line.get("enc") or {})})
    if encs:
        p = weather_figure(
            inp.weather,
            encs,
            events,
            out / f"weather-{inp.night}.png",
            static=static,
            dynamic=dynamic,
            window=window,
            title=f"site weather, {inp.night} ({', '.join(encs)})",
        )
        if p is not None:
            files.append(p)
    p = timeline_figure(
        events, out / f"timeline-{inp.night}.png", window=window, title=f"telescopes, {inp.night}"
    )
    if p is not None:
        files.append(p)
    return files
