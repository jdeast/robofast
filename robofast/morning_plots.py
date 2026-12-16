"""The morning report's plots (docs/morning_report.md, "Plots"): PNGs
written next to the report and attached to its email.

* ``weather-<night>-<enclosure>.png``: one figure per enclosure, from the
  telemetry recorder's weather lines (``weather-<night>.jsonl``,
  docs/telemetry.md): rain, pressure, wind gust, wind, wind direction,
  humidity, dew point, temperature, sky temperatures, the all-sky clear
  fraction, the Sun's altitude and the verdicts (the bridge's and the
  supervisor's), as the legacy weather plot had them. The weather bridge's
  close limits are shaded red, its open limits drawn as dashed lines (from
  ``--weather-config``, the bridge's own config, dynamic limits included;
  without it, from the limits its reasons quote). The Sun above -12 deg is
  shaded yellow, the enclosure closed grey; the supervisor's decisions from
  the timeline are vertical lines: opened (green), closed (black), closed
  for the weather (red), unsafe (red dotted).
* ``timeline-<night>.png``: one row per telescope, its state through the
  night from the sequencer's timeline events: slewing, acquiring,
  autofocus, guiding, exposing, idle, over its enclosure's closed spans.

matplotlib (the ``plots`` extra) is imported here only, with the Agg
backend; :mod:`robofast.morning` skips the plots without it.
"""

from __future__ import annotations

import io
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


def _marks(ax: Any, marks: list[tuple[datetime, str]]) -> None:
    style = {
        "open": dict(color="#008a17", linewidth=1.0),
        "close": dict(color="#191919", linewidth=1.0),
        "weather_close": dict(color=CLOSE_SHADE, linewidth=1.4),
        "unsafe": dict(color=CLOSE_SHADE, linewidth=0.8, linestyle=":"),
    }
    for t, kind in marks:
        ax.axvline(t, zorder=3, **style[kind])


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


def weather_figure(
    lines: list[dict[str, Any]],
    enclosure: str,
    events: list[dict[str, Any]],
    path: str | Path,
    *,
    static: Limits | None = None,
    dynamic: dict[tuple[str, str], Any] | None = None,
    window: tuple[Any, Any] | None = None,
    title: str = "",
) -> Path | None:
    """The weather plot of one enclosure (module doc) to ``path``; None if
    it has no weather data."""
    series = weather_series(lines, enclosure)
    if not series:
        return None
    if static is None:
        static, dynamic = limits_from_reasons(lines, enclosure), {}
    dynamic = dynamic or {}
    t0, t1 = window if window and window[0] is not None else night_window(lines, events)
    panels = []
    sky = sky_sensors(lines, enclosure, dynamic)
    for name, unit, fields in PANELS:
        if name == "sky temperature":
            fields = (*fields, *sorted(sky - set(fields)))
        keys = [k for k in series if k[1] in fields]
        keys.sort(key=lambda k: (fields.index(k[1]), k[0]))
        if keys and any(math.isfinite(v) for k in keys for v in series[k][1]):
            panels.append((name, unit, keys))
    verdict = [
        (
            line["_t"],
            _num(float(((line.get("enc") or {}).get(enclosure) or {}).get("safe") is True)),
            _num(float((_bridge(line, enclosure) or {}).get("safe") is True)),
        )
        for line in lines
    ]
    sun_key = next((k for k in series if k[1] == "altitude"), None)
    sun = series[sun_key] if sun_key else None
    closed = closed_spans(events, enclosure, t0, t1)
    marks = [(t, k) for t, k in decisions(events, enclosure) if t0 <= t <= t1]
    n = len(panels) + 1
    fig, axes = plt.subplots(
        n, 1, figsize=(WIDTH, PANEL_HEIGHT * n + 0.9), sharex=True, layout="constrained"
    )
    for ax, (name, unit, keys) in zip(axes, panels, strict=False):
        values = []
        for i, k in enumerate(keys):
            ts, vs = series[k]
            ax.plot(ts, vs, color=COLORS[i % len(COLORS)], linewidth=1.0, label=f"{k[0]}.{k[1]}")
            values += [v for t, v in zip(ts, vs, strict=True) if t0 <= t <= t1]
        _draw_limits(ax, keys, static, dynamic, series, values)
        _backdrop(ax, closed, sun)
        _marks(ax, marks)
        _style(ax, name, unit)
        if len(keys) > 1:
            ax.legend(fontsize=6, loc="upper left", ncols=min(len(keys), 4), frameon=False)
    ax = axes[-1]
    if verdict:
        ts = [v[0] for v in verdict]
        ax.step(ts, [v[1] + 0.04 for v in verdict], where="post", color=COLORS[0],
                linewidth=1.2, label="supervisor safe")  # fmt: skip
        ax.step(ts, [v[2] - 0.04 for v in verdict], where="post", color=COLORS[1],
                linewidth=1.2, label="bridge safe")  # fmt: skip
    ax.set_ylim(-0.2, 1.2)
    ax.set_yticks([0, 1], ["unsafe", "safe"])
    ax.legend(fontsize=6, loc="upper left", ncols=2, frameon=False)
    _backdrop(ax, closed, sun)
    _marks(ax, marks)
    _style(ax, "verdict", "")
    _time_axis(ax, t0, t1)
    fig.suptitle(
        (title or f"{enclosure} weather")
        + "\nred: close limit (shaded), open limit (dashed); grey: closed; yellow: Sun > -12;"
        " lines: opened (green), closed (black), closed for weather (red), unsafe (dotted)",
        fontsize=8,
    )
    return _save(fig, path)


#: The telescope states, in legend order, with their colors.
STATES = {
    "slewing": COLORS[6],
    "acquiring": COLORS[3],
    "autofocus": COLORS[4],
    "guiding": COLORS[0],
    "exposing": COLORS[2],
    "idle": "#cccccc",
}


def telescope_states(
    events: list[dict[str, Any]], t1: datetime
) -> dict[str, list[tuple[datetime, datetime, str]]]:
    """Each telescope's (start, end, state) spans from the sequencer's events."""
    spans: dict[str, list[tuple[datetime, datetime, str]]] = defaultdict(list)
    current: dict[str, tuple[datetime, str]] = {}
    guiding: dict[str, bool] = defaultdict(bool)
    focus: list[tuple[str, datetime, datetime]] = []

    def enter(tel: str, t: datetime, state: str) -> None:
        prev = current.get(tel)
        if prev is not None and prev[1] == state:
            return
        if prev is not None and t > prev[0]:
            spans[tel].append((prev[0], t, prev[1]))
        current[tel] = (t, state)

    for e in events:
        d = e["detail"] if isinstance(e["detail"], dict) else {}
        tel = d.get("telescope")
        if not isinstance(tel, str) or not e["source"].endswith("-sequencer"):
            continue
        w, t = e["what"], _to_utc(e["t"])
        if w == "target_start":
            guiding[tel] = False
            enter(tel, t, "slewing")
        elif w == "on_target":
            enter(tel, t, "acquiring")
        elif w == "guiding":
            guiding[tel] = True
            enter(tel, t, "guiding")
        elif w in ("spectrum_started", "spectrum_joined", "exposure_started"):
            enter(tel, t, "exposing")
        elif w in ("spectrum_done", "exposure_complete", "spectrum_dropped"):
            enter(tel, t, "guiding" if guiding[tel] else "idle")
        elif w in ("fau_autofocus", "fau_autofocus_failed"):
            wall = d.get("wall")
            if isinstance(wall, int | float) and wall > 0:
                focus.append((tel, t - timedelta(seconds=float(wall)), t))
        elif w in (
            "guiding_stopped",
            "observation_failed",
            "acquisition_failed",
            "telescope_idle",
            "telescope_done",
            "telescope_error",
            "giving_up",
        ):
            if w != "telescope_idle":
                guiding[tel] = False
            if w != "guiding_stopped" or current.get(tel, (t, ""))[1] != "exposing":
                enter(tel, t, "idle")
    for tel, (t0, state) in current.items():
        if t1 > t0:
            spans[tel].append((t0, t1, state))
    for tel, a, b in focus:
        spans[tel].append((a, b, "autofocus"))
    return dict(spans)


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
    spans = telescope_states(events, t1)
    tels = sorted(spans)
    if not tels:
        return None
    enc_of = {}
    for e in events:
        d = e["detail"] if isinstance(e["detail"], dict) else {}
        if isinstance(d.get("telescope"), str) and e["source"].endswith("-sequencer"):
            enc_of.setdefault(d["telescope"], enclosure_of(e["source"]))
    fig, ax = plt.subplots(figsize=(WIDTH, 0.55 * len(tels) + 1.6), layout="constrained")
    for i, tel in enumerate(tels):
        for a, b in closed_spans(events, enc_of.get(tel, ""), t0, t1):
            ax.broken_barh(
                [(mdates.date2num(a), mdates.date2num(b) - mdates.date2num(a))],
                (i - 0.45, 0.9),
                facecolors=CLOSED_SHADE,
                alpha=0.25,
                linewidth=0,
            )
        by_state: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for a, b, state in spans[tel]:
            a, b = max(a, t0), min(b, t1)
            if b > a:
                by_state[state].append(
                    (mdates.date2num(a), mdates.date2num(b) - mdates.date2num(a))
                )
        for state, bars in by_state.items():
            h = 0.5 if state != "autofocus" else 0.7
            ax.broken_barh(bars, (i - h / 2, h), facecolors=STATES[state], linewidth=0)
    ax.set_yticks(range(len(tels)), tels)
    ax.set_ylim(-0.6, len(tels) - 0.4)
    ax.invert_yaxis()
    handles = [plt.Rectangle((0, 0), 1, 1, color=c) for c in STATES.values()]
    handles.append(plt.Rectangle((0, 0), 1, 1, color=CLOSED_SHADE, alpha=0.25))
    ax.legend(handles, [*STATES, "enclosure closed"], fontsize=7, ncols=7, frameon=False,
              loc="upper center", bbox_to_anchor=(0.5, -0.25))  # fmt: skip
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.tick_params(labelsize=8)
    _time_axis(ax, t0, t1)
    ax.set_title(title or "telescopes", fontsize=9)
    return _save(fig, path)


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
    for enc in encs:
        p = weather_figure(
            inp.weather,
            enc,
            events,
            out / f"weather-{inp.night}-{enc}.png",
            static=static,
            dynamic=dynamic,
            window=window,
            title=f"{enc} weather, {inp.night}",
        )
        if p is not None:
            files.append(p)
    p = timeline_figure(
        events, out / f"timeline-{inp.night}.png", window=window, title=f"telescopes, {inp.night}"
    )
    if p is not None:
        files.append(p)
    return files
