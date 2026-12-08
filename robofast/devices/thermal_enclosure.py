"""The KiwiSpec thermal enclosure's temperatures, from its daily CSV log.

The enclosure around KiwiSpec is run by a LabVIEW application on a Windows
PC of its own ("Thermal Enclosure Control"). About every 5 s it appends a
row to a daily log, ``Thermal Enclosure Log YYYY-MM-DD UTC.csv`` (a new
file at 00:00 UTC), on a share the site gateway mounts. robofast only reads
that file; it sends nothing to the enclosure's PC (docs/kiwispec.md,
"The thermal enclosure").

The file::

    Date,Time,Time System,Enclosure Setpoint Temperature,...,Spare 2 Temperature
    '2026-12-07','21:48:28',UTC,25.0,16.7803,17.7877,NaN,19.0090,...,NaN

Date and time are quoted with ``'``, lines end in CRLF, and a sensor that is
missing or disabled reads ``NaN`` (None here). Columns are mapped **by
name**, from the file's own header, so a column added, removed or moved
changes nothing but the readings it carries. The aggregate columns get
fixed keys (:data:`AGGREGATES`); every other ``... Temperature`` column is
a sensor, keyed from its name (``ENC 1-1 Air top South corner`` ->
``enc1_1``, ``Spare 2`` -> ``spare_2``), its full name kept in ``labels``.

Two ways to read it (``dir`` is the log directory in either case):

* a path on this host (the share mounted here): the header line and the
  file's last ``tail_bytes``; the read runs in a thread bounded by
  ``timeout`` (a network mount can hang), and while one is stuck no second
  one starts;
* ``"ssh": "host-alias"``: ``head -n 1`` and ``tail -n tail_lines`` of the
  file on that host, over ``ssh -o BatchMode=yes`` (keys only, as
  :mod:`robofast.diskwatch`), killed at ``timeout``.

The newest complete row wins: a partial last line (the application is
writing it) and any row that does not parse are skipped. Just after 00:00
UTC, while today's file is missing or has no row yet, yesterday's is read.
The row's own time is the measurement time; how old it is, and how far the
inside average is from the set point, are judged each time (:func:`checks`):
both are **warnings** only, never alarms.

``python -m robofast.devices.thermal_enclosure --config kiwispec.json``
reads once (the ``thermal_enclosure`` section of a KiwiSpec service
config, or a file holding only that section) and prints the reading and
its warnings.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import datetime
import json
import math
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: The daily log's name; ``{date}`` is the UTC date, YYYY-MM-DD.
FILE_PATTERN = "Thermal Enclosure Log {date} UTC.csv"
#: The aggregate columns and their keys.
AGGREGATES = {
    "Enclosure Setpoint Temperature": "setpoint",
    "Average Inside Temperature": "inside_avg",
    "Average Inside Air Temperature": "air_avg",
    "Average Outside Temperature": "outside_avg",
    "Controller Sensor Temperature": "controller",
}
TIME_COLUMNS = ("Date", "Time", "Time System")
_ENC = re.compile(r"^ENC\s*(\d+)\s*-\s*(\d+)\b", re.IGNORECASE)
#: Exit status of the remote command when the file does not exist.
_MISSING = 3


class EnclosureLogError(Exception):
    """The log could not be read or holds no complete row."""


def column_key(name: str) -> str:
    """The key of a column (module doc)."""
    name = " ".join(name.split())
    if name in AGGREGATES:
        return AGGREGATES[name]
    m = _ENC.match(name)
    if m:
        return f"enc{m.group(1)}_{m.group(2)}"
    stem = re.sub(r"\s*Temperature$", "", name, flags=re.IGNORECASE)
    return re.sub(r"[^a-z0-9]+", "_", stem.lower()).strip("_") or "column"


def _label(name: str) -> str:
    return re.sub(r"\s*Temperature$", "", " ".join(name.split()), flags=re.IGNORECASE)


def _number(raw: str) -> float | None:
    try:
        v = float(raw.strip().strip("'\""))
    except ValueError:
        return None
    return v if math.isfinite(v) else None


@dataclass(frozen=True)
class EnclosureRow:
    """One row of the log: its UTC time, and every temperature column by
    key (None: NaN or unreadable)."""

    time: datetime.datetime
    values: dict[str, float | None]
    #: key -> the column's name, without "Temperature".
    labels: dict[str, str] = field(default_factory=dict)


def parse(text: str) -> list[EnclosureRow]:
    """The complete rows of a log's text: its header line, then any number
    of data lines (another copy of the header is skipped). A last line with
    no line end, a line whose field count differs from the header's, and a
    row whose date or time does not parse or whose time system is not UTC
    are skipped."""
    lines = text.split("\n")
    if lines and lines[-1] != "":
        lines = lines[:-1]  # being written: no line end yet
    lines = [ln.rstrip("\r") for ln in lines if ln.strip()]
    if not lines or not lines[0].startswith("Date,"):
        raise EnclosureLogError("no header line (Date,Time,...)")
    header = [h.strip() for h in lines[0].split(",")]
    index = {h: i for i, h in enumerate(header)}
    missing = [c for c in TIME_COLUMNS if c not in index]
    if missing:
        raise EnclosureLogError(f"header has no {missing}")
    temps = [
        (i, column_key(h), _label(h))
        for i, h in enumerate(header)
        if h not in TIME_COLUMNS and h.lower().endswith("temperature")
    ]
    labels = {k: lab for _, k, lab in temps}
    rows = []
    for ln in lines[1:]:
        f = ln.split(",")
        if len(f) != len(header) or ln.startswith("Date,"):
            continue
        if f[index["Time System"]].strip().strip("'\"").upper() != "UTC":
            continue
        stamp = f"{f[index['Date']].strip()} {f[index['Time']].strip()}".replace("'", "")
        try:
            t = datetime.datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        rows.append(
            EnclosureRow(
                t.replace(tzinfo=datetime.UTC),
                {k: _number(f[i]) for i, k, _ in temps},
                labels,
            )
        )
    return rows


@dataclass
class ThermalEnclosureConfig:
    """The ``thermal_enclosure`` section of the KiwiSpec service's config."""

    #: The log directory: on this host, or on ``ssh``'s host.
    dir: str
    #: Read through ssh to this host (an alias in ~/.ssh/config); None: ``dir`` is local.
    ssh: str | None = None
    ssh_command: list[str] = field(default_factory=lambda: ["ssh"])
    connect_timeout: float = 10.0
    #: The daily log's name (``{date}``: YYYY-MM-DD, UTC).
    file_pattern: str = FILE_PATTERN
    #: How much of the file's end is read (local bytes; ssh lines).
    tail_bytes: int = 16384
    tail_lines: int = 20
    #: Seconds between reads (the service's loop), and the bound on one.
    interval: float = 60.0
    timeout: float = 30.0
    #: A warning when the newest row is older than this (s).
    stale_after: float = 600.0
    #: A warning when |inside average - set point| exceeds this (C).
    tolerance: float = 1.0
    #: Each night's samples (one per read, a new row only) go to
    #: ``<log_dir>/<night>/thermal_enclosure.jsonl`` (the morning report
    #: reads them under its data root). None: not logged.
    log_dir: str | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ThermalEnclosureConfig:
        if not isinstance(d, dict):
            raise ValueError(f"thermal_enclosure: an object, not {d!r}")
        d = {k: v for k, v in d.items() if not k.startswith("_")}
        known = {f.name for f in dataclasses.fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"thermal_enclosure: unknown keys {sorted(unknown)}")
        if not d.get("dir"):
            raise ValueError("thermal_enclosure: 'dir' (the log directory) is required")
        if "{date}" not in d.get("file_pattern", FILE_PATTERN):
            raise ValueError("thermal_enclosure.file_pattern must contain {date}")
        if "ssh_command" in d:
            # $CREDENTIALS_DIRECTORY (systemd LoadCredential=: the ssh key) is expanded.
            d["ssh_command"] = [os.path.expandvars(str(x)) for x in d["ssh_command"]]
        cfg = cls(**d)
        for name in ("interval", "timeout", "stale_after", "tolerance", "connect_timeout"):
            if not float(getattr(cfg, name)) > 0:
                raise ValueError(f"thermal_enclosure.{name} must be > 0")
        if cfg.tail_bytes < 1024 or cfg.tail_lines < 1:
            raise ValueError("thermal_enclosure: tail_bytes >= 1024, tail_lines >= 1")
        return cfg

    def file_name(self, day: datetime.date) -> str:
        return self.file_pattern.format(date=day.isoformat())


def snapshot(row: EnclosureRow, file: str | None = None) -> dict[str, Any]:
    """A row as the service reports it (``/status`` readings
    ``thermal_enclosure``, the frame result, the night's log)."""
    v = row.values
    inside, sp = v.get("inside_avg"), v.get("setpoint")
    out: dict[str, Any] = {"time": row.time.isoformat()}
    out |= {k: v.get(k) for k in AGGREGATES.values()}
    out["inside_minus_setpoint"] = (
        None if inside is None or sp is None else round(inside - sp, 4)
    )
    out["sensors"] = {k: x for k, x in v.items() if k not in AGGREGATES.values()}
    out["labels"] = {k: row.labels[k] for k in out["sensors"] if k in row.labels}
    if file is not None:
        out["file"] = file
    return out


def age(snap: dict[str, Any], now: datetime.datetime) -> float | None:
    """Seconds since a snapshot's row was written (None: no time)."""
    try:
        return (now - datetime.datetime.fromisoformat(snap["time"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return None


def checks(
    snap: dict[str, Any] | None, cfg: ThermalEnclosureConfig, now: datetime.datetime
) -> list[str]:
    """The warnings of a snapshot now: stale, or the inside average off the
    set point by more than ``tolerance``."""
    if not snap:
        return []
    warns = []
    a = age(snap, now)
    if a is None or a > cfg.stale_after:
        mins = "?" if a is None else f"{a / 60:.0f}"
        warns.append(
            f"thermal enclosure log stale: newest row {snap.get('time')} ({mins} min old,"
            f" limit {cfg.stale_after / 60:g} min)"
        )
    d = snap.get("inside_minus_setpoint")
    if d is not None and abs(d) > cfg.tolerance:
        warns.append(
            f"thermal enclosure inside average {snap.get('inside_avg')} C, set point"
            f" {snap.get('setpoint')} C (off by {d:+.2f} C > {cfg.tolerance:g} C)"
        )
    elif d is None:
        warns.append("thermal enclosure inside average or set point unknown (NaN)")
    return warns


class ThermalEnclosure:
    """Reads the newest row of the enclosure's log (module doc)."""

    def __init__(
        self,
        config: ThermalEnclosureConfig,
        now: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        self.config = config
        self.now = now or (lambda: datetime.datetime.now(datetime.UTC))
        self._pending: asyncio.Future | None = None

    # -- one file ---------------------------------------------------------------

    def _local(self, name: str) -> str | None:
        p = Path(self.config.dir) / name
        try:
            with p.open("rb") as fh:
                head = fh.readline()
                size = fh.seek(0, os.SEEK_END)
                start = max(len(head), size - self.config.tail_bytes)
                fh.seek(start)
                tail = fh.read()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise EnclosureLogError(f"{p}: {exc}") from exc
        if start > len(head):
            tail = tail.split(b"\n", 1)[1] if b"\n" in tail else b""  # a partial first line
        return (head + tail).decode("utf-8", "replace")

    def _remote(self, name: str) -> str | None:
        c = self.config
        f = shlex.quote(f"{c.dir.rstrip('/')}/{name}")
        remote = f"test -f {f} || exit {_MISSING}; head -n 1 {f} && tail -n {c.tail_lines} {f}"
        cmd = [
            *c.ssh_command,
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={c.connect_timeout:g}",
            str(c.ssh),
            remote,
        ]
        try:
            p = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=c.timeout
            )
        except subprocess.TimeoutExpired:
            raise EnclosureLogError(f"ssh timed out after {c.timeout:g} s (killed)") from None
        except OSError as exc:
            raise EnclosureLogError(f"{cmd[0]}: {exc}") from exc
        if p.returncode == _MISSING:
            return None
        if p.returncode != 0:
            last = (p.stderr.decode("utf-8", "replace").strip().splitlines() or [""])[-1]
            raise EnclosureLogError(f"ssh exit {p.returncode}: {last}"[:200])
        return p.stdout.decode("utf-8", "replace")

    def _fetch(self, name: str) -> str | None:
        return self._remote(name) if self.config.ssh else self._local(name)

    # -- the newest row ---------------------------------------------------------

    def read_sync(self) -> tuple[EnclosureRow, str]:
        """The newest complete row and its file: today's (UTC) file, else
        yesterday's (just after the rollover)."""
        today = self.now().astimezone(datetime.UTC).date()
        why = []
        for day in (today, today - datetime.timedelta(days=1)):
            name = self.config.file_name(day)
            text = self._fetch(name)
            if text is None:
                why.append(f"{name}: missing")
                continue
            try:
                rows = parse(text)
            except EnclosureLogError as exc:
                why.append(f"{name}: {exc}")
                continue
            if rows:
                return max(rows, key=lambda r: r.time), name
            why.append(f"{name}: no complete row")
        raise EnclosureLogError("; ".join(why))

    async def read(self) -> dict[str, Any]:
        """:func:`snapshot` of the newest row, bounded by ``timeout``. The
        read runs in the default executor; one that does not come back is
        left to finish, and no second read starts until it has."""
        if self._pending is not None and not self._pending.done():
            raise EnclosureLogError("the previous read is still stuck (a hung mount?)")
        fut = asyncio.get_running_loop().run_in_executor(None, self.read_sync)
        fut.add_done_callback(_retrieve)
        self._pending = fut
        try:
            async with asyncio.timeout(self.config.timeout + 5.0):
                row, name = await asyncio.shield(fut)
        except TimeoutError:
            raise EnclosureLogError(f"read timed out after {self.config.timeout:g} s") from None
        return snapshot(row, name)

    def checks(self, snap: dict[str, Any] | None) -> list[str]:
        return checks(snap, self.config, self.now())


def _retrieve(fut: asyncio.Future) -> None:
    """Retrieve a read's exception (a read that timed out is never awaited)."""
    if not fut.cancelled():
        fut.exception()


def night_log_path(log_dir: str | Path, night: str) -> Path:
    """Where a night's samples go: ``<log_dir>/<night>/thermal_enclosure.jsonl``."""
    return Path(log_dir) / night / "thermal_enclosure.jsonl"


def append_night_log(path: Path, snap: dict[str, Any], warnings: list[str]) -> None:
    """Append one sample (without the sensors' names) and its warnings."""
    row = {k: v for k, v in snap.items() if k != "labels"} | {"warnings": warnings}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(row) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m robofast.devices.thermal_enclosure")
    ap.add_argument(
        "--config", required=True, help="a KiwiSpec service config, or only its section"
    )
    args = ap.parse_args(argv)
    raw = json.loads(Path(args.config).read_text())
    section = raw.get("thermal_enclosure", raw) if "dir" not in raw else raw
    if not section:
        print("no thermal_enclosure section", file=sys.stderr)
        return 2
    te = ThermalEnclosure(ThermalEnclosureConfig.from_dict(section))
    try:
        snap = asyncio.run(te.read())
    except EnclosureLogError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    warns = te.checks(snap)
    print(json.dumps({"reading": snap, "warnings": warns}, indent=1))
    return 1 if warns else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
