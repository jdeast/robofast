"""The night telemetry recorder: the evolving state of the night, kept with it
(docs/telemetry.md).

The observer console's aggregator (:mod:`robofast.console.aggregate`)
already gathers every service's status: the safety supervisor, the weather
bridge, the sequencer's status snapshot with its value registry, each
guider, the spectrograph, the operator holds. This service runs that same
aggregator every ``interval`` seconds (10 by default) and appends one compact
JSON line per snapshot to::

    <night_dir>/telemetry-<night>.jsonl.gz

and, every ``weather_interval`` seconds (60 by default), one line with every
weather source's values, per-source verdicts and reasons and the overall
verdict to::

    <night_dir>/weather-<night>.jsonl

``<night>`` is the site's night name (:class:`robofast.clock.NightRule`,
from the enclosure config's ``site``); a new file starts at the rule's
rollover.

Each telemetry line is its own gzip member (``gzip`` and ``zcat`` read the
concatenation as one stream), written and flushed at once, so a crash loses
at most the snapshot being written. A partial member left by a crash is cut
off when the file is next opened, so the file stays readable. The weather
file is plain JSON lines, with a partial last line cut off the same way.

Nothing here commands anything: every read is the aggregator's (a ``GET`` of
a status endpoint, bounded by ``status_timeout``, or a file read). A source
that does not answer is recorded as unreachable, and a snapshot that fails
altogether is recorded as an error line; the recorder never stops for
either.

``python -m robofast.telemetry --config console.json`` runs it (the
console's config: its ``enclosures``, ``status_timeout`` and a
``telemetry`` section), or ``--config aqawan1.json --night-dir DIR`` on one
enclosure config; ``--once`` gathers and prints one telemetry line.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fnmatch
import gzip
import json
import logging
import math
import os
import signal
import sys
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from robofast.clock import NightRule
from robofast.config import load_config

log = logging.getLogger(__name__)

#: The telemetry line format's version (``"v"`` in every line).
SCHEMA = 1
#: Registry values never recorded (static for the night, or bulky):
#: ``fnmatch`` patterns on the registry name (``site.latitude``, ``t1.camera.name``).
DEFAULT_EXCLUDE = (
    "site.*",
    "software.*",
    "*.tel.eqsys",
    "*.tel.driverinfo",
    "*.camera.name",
    "*.camera.sensor",
    "*.camera.pixsize_*",
    "*.camera.egain",
    "*.camera.max_adu",
    "*.camera.xsize",
    "*.camera.ysize",
    "*.camera.readout_modes",
)
#: The longest string value recorded as is (longer ones are cut).
MAX_STRING = 120
#: Guider status fields recorded besides its telemetry summary.
GUIDER_FIELDS = ("state", "reason", "guide_mode", "reacquisitions", "offloads")
#: Spectrograph job fields recorded.
JOB_FIELDS = ("id", "kind", "state", "phase", "error", "frames_done", "frames", "object")


@dataclass
class TelemetryConfig:
    """The recorder's settings (``telemetry`` in its config; docs/telemetry.md)."""

    #: Where the night files go (required).
    night_dir: str = ""
    #: Seconds between telemetry snapshots, and between weather lines.
    interval: float = 10.0
    weather_interval: float = 60.0
    #: Registry values left out (fnmatch patterns on the full name), in
    #: addition to ``DEFAULT_EXCLUDE``.
    exclude: list[str] = field(default_factory=list)
    #: The bound on each read (s); None: the console's ``status_timeout``.
    status_timeout: float | None = None
    #: The bound on a whole snapshot (s), past the reads' own bounds.
    snapshot_timeout: float = 8.0

    def __post_init__(self) -> None:
        if self.interval <= 0 or self.weather_interval <= 0:
            raise ValueError("telemetry: interval and weather_interval must be positive")

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None, where: str) -> TelemetryConfig:
        d = dict(d or {})
        d.pop("_note", None)
        bad = set(d) - {f.name for f in fields(cls)}
        if bad:
            raise ValueError(f"{where}: telemetry: unknown keys {sorted(bad)}")
        return cls(**d)


# -- compacting --------------------------------------------------------------------------


def _num(x: float) -> float | str | None:
    if not math.isfinite(x):
        return str(x)
    if abs(x) >= 1e6:
        return round(x, 3)
    return float(f"{x:.6g}")


def compact(v: Any, depth: int = 0) -> Any:
    """``v`` made small: floats to 6 significant digits, long strings cut,
    long lists cut to their last 8 entries, nesting past 3 levels dropped."""
    if isinstance(v, bool) or v is None or isinstance(v, int):
        return v
    if isinstance(v, float):
        return _num(v)
    if isinstance(v, str):
        return v if len(v) <= MAX_STRING else v[: MAX_STRING - 1] + "~"
    if depth >= 3:
        return None
    if isinstance(v, dict):
        return {str(k): compact(x, depth + 1) for k, x in v.items()}
    if isinstance(v, list | tuple):
        return [compact(x, depth + 1) for x in list(v)[-8:]]
    return compact(str(v), depth)


def _pick(d: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(d, dict):
        return {}
    return {k: compact(d[k]) for k in keys if d.get(k) is not None}


def _scalar(v: Any) -> bool:
    return v is None or isinstance(v, bool | int | float | str)


class Compactor:
    """Turns one aggregator document into one telemetry line (docs/telemetry.md,
    "The telemetry line"). Keeps, per file, which alarm texts it has written,
    so each alarm's text is written once and its id after that."""

    def __init__(self, exclude: tuple[str, ...] | list[str] = ()) -> None:
        self.exclude = tuple(DEFAULT_EXCLUDE) + tuple(exclude)
        self.alarms_seen: set[str] = set()

    def reset(self) -> None:
        """A new file: every alarm's text is written again."""
        self.alarms_seen.clear()

    def excluded(self, name: str) -> bool:
        return any(fnmatch.fnmatchcase(name, p) for p in self.exclude)

    def line(self, doc: dict[str, Any], night: str) -> dict[str, Any]:
        out: dict[str, Any] = {"t": doc.get("time"), "night": night, "v": SCHEMA, "enc": {}}
        texts: dict[str, list[Any]] = {}
        for name, enc in (doc.get("enclosures") or {}).items():
            out["enc"][name] = self.enclosure(enc, texts)
        site = doc.get("site") or {}
        site_alarms = self._alarms(site.get("alarms"), texts)
        if site_alarms:
            out["site"] = {"alarms": site_alarms}
        if texts:
            out["alarm_text"] = texts
        return out

    def _alarms(self, alarms: Any, texts: dict[str, list[Any]]) -> list[str]:
        ids = []
        for a in alarms or []:
            if not isinstance(a, dict) or "id" not in a:
                continue
            ids.append(a["id"])
            if a["id"] not in self.alarms_seen:
                self.alarms_seen.add(a["id"])
                texts[a["id"]] = [
                    a.get("level"),
                    a.get("source"),
                    compact(str(a.get("text", ""))),
                ]
        return ids

    def enclosure(self, enc: Any, texts: dict[str, list[Any]]) -> dict[str, Any]:
        if not isinstance(enc, dict):
            return {"error": "no document"}
        if enc.get("error"):
            return {"error": compact(str(enc["error"]))}
        raw = enc.get("_raw") or {}
        values = raw.get("values") or {}
        tel_names = list((enc.get("telescopes") or {}).keys())
        out: dict[str, Any] = {
            "sup": self._supervisor(enc.get("enclosure") or {}),
            "wx": self._weather_verdict(enc.get("weather") or {}),
            "seq": self._sequencer(enc.get("sequencer") or {}),
            "tel": {},
        }
        per_tel, other = self._values(values, tel_names)
        guiders = raw.get("guiders") or {}
        for t, tv in (enc.get("telescopes") or {}).items():
            out["tel"][t] = self._telescope(t, tv, per_tel.get(t, ({}, [])), guiders.get(t))
        if other[0]:
            out["values"] = other[0]
        if other[1]:
            out["stale"] = other[1]
        spec = self._spectrograph(enc.get("spectrograph"), raw.get("spectrograph"))
        if spec is not None:
            out["spec"] = spec
        out["alarms"] = self._alarms(enc.get("alarms"), texts)
        return out

    @staticmethod
    def _supervisor(n: dict[str, Any]) -> dict[str, Any]:
        if not n.get("reachable"):
            return {"ok": False}
        out: dict[str, Any] = {"ok": True}
        out.update(
            _pick(
                n,
                (
                    "shutter",
                    "safe",
                    "reason",
                    "open_allowed",
                    "fault",
                    "shutter_hold_for",
                    "duty",
                    "heartbeat_age",
                    "orphaned_for",
                ),
            )
        )
        mode = n.get("mode")
        if isinstance(mode, dict):
            out["mode"] = compact(mode.get("mode") or mode.get("name"))
        lease = n.get("lease")
        if isinstance(lease, dict):
            out["lease"] = _pick(
                lease, ("id", "holder", "live", "opened", "revoked", "released", "quarantined")
            )
        holds = n.get("holds")
        if holds:
            out["holds"] = {
                str(k): compact((h or {}).get("reason") if isinstance(h, dict) else h)
                for k, h in holds.items()
            }
        return out

    @staticmethod
    def _weather_verdict(w: dict[str, Any]) -> dict[str, Any]:
        out = {"safe": w.get("safe"), "reason": compact(w.get("reason"))}
        b = w.get("bridge")
        if isinstance(b, dict):
            if not b.get("reachable"):
                out["bridge"] = {"ok": False}
            else:
                out["bridge"] = {
                    "ok": True,
                    "safe": b.get("safe"),
                    "state": b.get("state"),
                    "would_close": compact(b.get("would_close") or []),
                }
        return out

    @staticmethod
    def _sequencer(s: dict[str, Any]) -> dict[str, Any]:
        out = _pick(s, ("running", "age", "generation", "quarantined", "needs_operator"))
        sp = s.get("spectrograph")
        if isinstance(sp, dict):
            out["spec"] = _pick(sp, ("down", "failures", "restarts"))
        if s.get("detail"):
            out["detail"] = compact(s["detail"])
        return out

    def _values(
        self, values: dict[str, Any], tels: list[str]
    ) -> tuple[dict[str, tuple[dict[str, Any], list[str]]], tuple[dict[str, Any], list[str]]]:
        """The registry, split per telescope (``<tel>.`` cut off) and the rest:
        (values, stale names) each."""
        per: dict[str, tuple[dict[str, Any], list[str]]] = {t: ({}, []) for t in tels}
        other: tuple[dict[str, Any], list[str]] = ({}, [])
        for name in sorted(values):
            entry = values[name]
            if self.excluded(name):
                continue
            value = entry.get("value") if isinstance(entry, dict) else entry
            if not _scalar(value):
                continue  # lists and mappings: bulky, not a reading
            tel, _, rest = name.partition(".")
            vals, stale = per[tel] if tel in per and rest else other
            key = rest if tel in per and rest else name
            vals[key] = compact(value)
            if isinstance(entry, dict) and entry.get("stale"):
                stale.append(key)
        return per, other

    @staticmethod
    def _telescope(
        tel: str, tv: dict[str, Any], values: tuple[dict[str, Any], list[str]], guider: Any
    ) -> dict[str, Any]:
        out = _pick(tv, ("state", "exposing", "consecutive_errors", "frames_failed"))
        cur = tv.get("current")
        if isinstance(cur, dict):
            out["current"] = _pick(cur, ("request", "configuration", "observation", "leader"))
        if isinstance(tv.get("hold"), dict):
            out["hold"] = compact(tv["hold"].get("reason") or True)
        if tv.get("manual"):
            out["manual"] = True
        out["values"] = values[0]
        if values[1]:
            out["stale"] = values[1]
        g = tv.get("guider")
        if isinstance(g, dict):
            if not g.get("reachable"):
                out["guider"] = {"ok": False}
            else:
                gd: dict[str, Any] = {"ok": True}
                gd.update(_pick(guider, GUIDER_FIELDS) if isinstance(guider, dict) else {})
                gd.setdefault("state", g.get("state"))
                tm = guider.get("telemetry") if isinstance(guider, dict) else None
                if isinstance(tm, dict):
                    gd["tm"] = {k: compact(v) for k, v in tm.items() if v is not None}
                if isinstance(guider, dict) and isinstance(guider.get("mount"), dict):
                    gd["mount_offset"] = compact(guider["mount"].get("offset_total"))
                if isinstance(guider, dict) and isinstance(guider.get("tiptilt"), dict):
                    gd["tiptilt"] = compact(guider["tiptilt"].get("position"))
                out["guider"] = gd
        return out

    @staticmethod
    def _spectrograph(view: Any, raw: Any) -> dict[str, Any] | None:
        if view is None:
            return None
        if not isinstance(view, dict) or not view.get("reachable"):
            return {"ok": False}
        out: dict[str, Any] = {"ok": True, "busy": compact(view.get("busy"))}
        if isinstance(view.get("job"), dict):
            out["job"] = _pick(view["job"], JOB_FIELDS)
        readings = raw.get("readings") if isinstance(raw, dict) else None
        if isinstance(readings, dict):
            flat: dict[str, Any] = {}
            for k, r in sorted(readings.items()):
                _flatten(str(k), r.get("value") if isinstance(r, dict) else r, flat)
            out["readings"] = flat
        else:  # the panel's fields: [label, value, digits, unit]
            out["readings"] = {
                str(f[0]): compact(f[1])
                for f in view.get("fields") or []
                if isinstance(f, list) and len(f) >= 2 and _scalar(f[1])
            }
        for k in ("led_on", "backlight_on"):
            if view.get(k) is not None:
                out[k] = view[k]
        return out


#: Keys of a structured spectrograph reading left out (static or bulky).
SKIP_READING_KEYS = ("labels", "file", "time")


def _flatten(name: str, v: Any, out: dict[str, Any], depth: int = 0) -> None:
    """A reading's scalars as ``name``, ``name.sub``, ``name.sub.sub``
    (the chiller's and thermal enclosure's readings are mappings)."""
    if _scalar(v):
        out[name] = compact(v)
    elif isinstance(v, dict) and depth < 2:
        for k, x in v.items():
            if k not in SKIP_READING_KEYS:
                _flatten(f"{name}.{k}", x, out, depth + 1)


def weather_line(doc: dict[str, Any], night: str) -> dict[str, Any]:
    """The weather line (docs/telemetry.md, "The weather line"): per
    enclosure, the supervisor's verdict and the weather bridge's whole status
    as the console sees it. An enclosure reading the same bridge as one
    before it says so (``same_as``) instead of repeating it."""
    out: dict[str, Any] = {"t": doc.get("time"), "night": night, "v": SCHEMA, "enc": {}}
    seen: dict[str, str] = {}
    for name, enc in (doc.get("enclosures") or {}).items():
        if not isinstance(enc, dict) or enc.get("error"):
            out["enc"][name] = {"error": "could not gather status"}
            continue
        w = enc.get("weather") or {}
        entry: dict[str, Any] = {"safe": w.get("safe"), "reason": compact(w.get("reason"))}
        b = w.get("bridge")
        if b is None:
            entry["bridge"] = None
        elif not b.get("reachable"):
            entry["bridge"] = {"ok": False}
        else:
            bridge = {
                "ok": True,
                **{
                    k: compact(b.get(k))
                    for k in (
                        "time",
                        "safe",
                        "state",
                        "limits",
                        "reasons",
                        "would_close",
                        "rain_until",
                        "alarms",
                    )
                },
                "sources": {
                    sname: {
                        "state": s.get("state"),
                        "required": s.get("required"),
                        "fresh": s.get("fresh"),
                        "age": compact(s.get("age")),
                        "reasons": compact(s.get("reasons") or []),
                        "values": {
                            k: compact(v) for k, v in (s.get("values") or {}).items() if _scalar(v)
                        },
                    }
                    for sname, s in (b.get("sources") or {}).items()
                    if isinstance(s, dict)
                },
            }
            key = json.dumps(bridge, sort_keys=True)
            if key in seen:
                bridge = {"ok": True, "same_as": seen[key]}
            else:
                seen[key] = name
            entry["bridge"] = bridge
        out["enc"][name] = entry
    return out


def dumps(obj: Any) -> bytes:
    return (json.dumps(obj, separators=(",", ":"), default=str) + "\n").encode()


# -- the files ---------------------------------------------------------------------------


def gzip_valid_length(data: bytes) -> int:
    """The length of the whole gzip members at the start of ``data`` (a
    partial or corrupt member after them, left by a crash, is not counted)."""
    pos = 0
    while pos < len(data):
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            d.decompress(data[pos:])
        except zlib.error:
            break
        if not d.eof:
            break
        pos = len(data) - len(d.unused_data)
    return pos


class NightFile:
    """``<dir>/<prefix>-<night>.<suffix>``, appended one line (or batch) at a
    time, opened afresh for each write so nothing is buffered between them.
    A new night name starts a new file."""

    def __init__(self, directory: Path, prefix: str, *, gz: bool) -> None:
        self.dir = Path(directory)
        self.prefix = prefix
        self.gz = gz
        self.night: str | None = None
        self.path: Path | None = None

    def path_for(self, night: str) -> Path:
        return self.dir / f"{self.prefix}-{night}.{'jsonl.gz' if self.gz else 'jsonl'}"

    def _open_night(self, night: str) -> bool:
        """Switch to ``night``'s file, repairing a crash's partial tail.
        True: a new file for this process (the caller resets per-file state)."""
        if night == self.night:
            return False
        self.night, self.path = night, self.path_for(night)
        self.dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            data = self.path.read_bytes()
            good = gzip_valid_length(data) if self.gz else data.rfind(b"\n") + 1
            if good < len(data):
                log.warning(
                    "%s: cutting off %d bytes of a partial last %s",
                    self.path,
                    len(data) - good,
                    "member" if self.gz else "line",
                )
                with self.path.open("r+b") as f:
                    f.truncate(good)
        return True

    def append(self, night: str, data: bytes) -> bool:
        """Append ``data`` (whole lines) to ``night``'s file; True when that
        started a new file for this process."""
        new = self._open_night(night)
        assert self.path is not None
        payload = gzip.compress(data, mtime=0) if self.gz else data
        with self.path.open("ab") as f:
            f.write(payload)
            f.flush()
        return new


def read_lines(path: str | Path) -> list[dict[str, Any]]:
    """Every line of a telemetry or weather file (gzip or not), as dicts."""
    path = Path(path)
    raw = path.read_bytes()
    if path.suffix == ".gz":
        raw = gzip.decompress(raw[: gzip_valid_length(raw)])
    return [json.loads(x) for x in raw.splitlines() if x.strip()]


# -- the recorder ------------------------------------------------------------------------


class Recorder:
    """Gathers through an aggregator and writes the night's files (module doc)."""

    def __init__(
        self,
        aggregator: Any,
        config: TelemetryConfig,
        rule: NightRule,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.aggregator = aggregator
        self.config = config
        self.rule = rule
        self.now = now or (lambda: datetime.now(UTC))
        night_dir = Path(config.night_dir)
        self.telemetry = NightFile(night_dir, "telemetry", gz=True)
        self.weather = NightFile(night_dir, "weather", gz=False)
        self.compactor = Compactor(config.exclude)
        self._last_weather: float | None = None
        self.snapshots = 0
        self.errors = 0

    async def gather(self) -> dict[str, Any]:
        """One aggregator document, or an error document; never raises."""
        try:
            doc = await asyncio.wait_for(self.aggregator.collect(), self.config.snapshot_timeout)
        except Exception as exc:  # a snapshot that fails is a line, not a stop
            log.warning("telemetry: snapshot failed: %r", exc)
            self.errors += 1
            return {"error": f"{type(exc).__name__}: {exc}"[:200]}
        return doc

    async def tick(self, mono: float | None = None) -> dict[str, Any]:
        """Gather once and write the telemetry line (and the weather line if
        it is due at monotonic time ``mono``). Returns the telemetry line."""
        mono = time.monotonic() if mono is None else mono
        doc = await self.gather()
        when = self.now()
        night = self.rule.name(when)
        if night != self.telemetry.night:
            self.compactor.reset()  # a new file names every alarm again
        if "error" in doc:
            line: dict[str, Any] = {
                "t": when.isoformat(),
                "night": night,
                "v": SCHEMA,
                "error": doc["error"],
            }
        else:
            doc["time"] = when.isoformat()
            line = self.compactor.line(doc, night)
        try:
            self.telemetry.append(night, dumps(line))
        except OSError as exc:
            log.error("telemetry: cannot write %s: %r", self.telemetry.path, exc)
        self.snapshots += 1
        due = self._last_weather is None or mono - self._last_weather >= (
            self.config.weather_interval - 0.5 * self.config.interval
        )
        if due and "error" not in doc:
            self._last_weather = mono
            try:
                self.weather.append(night, dumps(weather_line(doc, night)))
            except OSError as exc:
                log.error("telemetry: cannot write %s: %r", self.weather.path, exc)
        return line

    async def run(self, stop: asyncio.Event | None = None) -> None:
        """Tick every ``interval`` (on a fixed grid: a slow snapshot delays
        the next one, a missed one is skipped) until ``stop`` is set."""
        stop = stop or asyncio.Event()
        interval = self.config.interval
        start = time.monotonic()
        n = 0
        while not stop.is_set():
            await self.tick()
            n = max(n + 1, math.ceil((time.monotonic() - start) / interval))
            delay = start + n * interval - time.monotonic()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), max(0.0, delay))


# -- configuration and the command line --------------------------------------------------


def night_rule(enclosures: dict[str, Any]) -> NightRule:
    """The night rule of the enclosures' ``site`` (they must agree)."""
    rules = {n: NightRule.from_site(e.site) for n, e in enclosures.items()}
    distinct = set(rules.values())
    if len(distinct) > 1:
        raise ValueError(
            f"the enclosures name nights by different rules: "
            f"{ {n: str(r) for n, r in rules.items()} }"
        )
    if not any(e.site for e in enclosures.values()):
        log.warning("no enclosure config has a 'site': nights are named in UTC")
    return next(iter(distinct)) if distinct else NightRule()


def load(
    path: str | Path, overrides: dict[str, Any] | None = None
) -> tuple[TelemetryConfig, dict[str, Any], float, Path | None]:
    """(settings, enclosures, the read bound, the disk watch file) from a
    console config (``enclosures``) or one enclosure config."""
    from robofast.console.aggregate import ConsoleEnclosure, _resolve

    path = Path(path)
    raw = load_config(path)
    base = path.parent
    if "enclosures" in raw:
        spec = raw["enclosures"]
        if not isinstance(spec, dict) or not spec:
            raise ValueError(f"{path}: 'enclosures' must name at least one enclosure")
        enclosures = {n: ConsoleEnclosure.from_spec(n, s, base) for n, s in spec.items()}
        timeout = float(raw.get("status_timeout", 2.0))
        disk = raw.get("diskwatch")
        diskwatch = None if disk is None else _resolve(disk, base)
    else:
        name = str(raw.get("name") or path.stem)
        enclosures = {name: ConsoleEnclosure.from_spec(name, str(path.resolve()), base)}
        timeout, diskwatch = 2.0, None
    settings = dict(raw.get("telemetry") or {})
    settings.update({k: v for k, v in (overrides or {}).items() if v is not None})
    config = TelemetryConfig.from_dict(settings, str(path))
    if not config.night_dir:
        raise ValueError(f"{path}: telemetry.night_dir (or --night-dir) is required")
    nd = Path(config.night_dir)
    if not nd.is_absolute() and "night_dir" in (raw.get("telemetry") or {}):
        config.night_dir = str(base / nd)
    for enc in enclosures.values():
        enc.requests = None  # the queue is not telemetry
    if config.status_timeout is not None:
        timeout = float(config.status_timeout)
    return config, enclosures, timeout, diskwatch


def build(
    config: TelemetryConfig,
    enclosures: dict[str, Any],
    timeout: float,
    diskwatch: Path | None,
    http: httpx.AsyncClient,
) -> Recorder:
    from robofast.console.aggregate import Aggregator

    agg = Aggregator(
        enclosures, http, timeout=timeout, record_lines=0, timeline_entries=0, diskwatch=diskwatch
    )
    return Recorder(agg, config, night_rule(enclosures))


async def serve(recorder: Recorder) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    log.info(
        "telemetry: every %g s (weather every %g s) to %s",
        recorder.config.interval,
        recorder.config.weather_interval,
        recorder.config.night_dir,
    )
    await recorder.run(stop)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(
        prog="python -m robofast.telemetry", description="The night telemetry recorder."
    )
    ap.add_argument("--config", required=True, help="the console's config, or one enclosure's")
    ap.add_argument("--night-dir", help="where the night files go (overrides the config)")
    ap.add_argument("--interval", type=float)
    ap.add_argument("--weather-interval", type=float)
    ap.add_argument("--once", action="store_true", help="print one telemetry line and exit")
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=args.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    overrides = {
        "night_dir": None if args.night_dir is None else os.path.abspath(args.night_dir),
        "interval": args.interval,
        "weather_interval": args.weather_interval,
    }
    if args.once and not args.night_dir:
        overrides["night_dir"] = "."  # not written
    try:
        config, enclosures, timeout, diskwatch = load(args.config, overrides)
        rule = night_rule(enclosures)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        ap.error(f"{args.config}: {exc}")

    async def go() -> None:
        async with httpx.AsyncClient(trust_env=False) as http:
            rec = build(config, enclosures, timeout, diskwatch, http)
            rec.rule = rule
            if args.once:
                doc = await rec.gather()
                when = rec.now()
                if "error" not in doc:
                    doc["time"] = when.isoformat()
                    line = rec.compactor.line(doc, rule.name(when))
                else:
                    line = doc
                sys.stdout.write(dumps(line).decode())
                return
            await serve(rec)

    asyncio.run(go())


if __name__ == "__main__":
    main()
