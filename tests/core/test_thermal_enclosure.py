"""The KiwiSpec thermal enclosure's log: the parser, the reader (a local
directory or ssh), the warnings, the KiwiSpec service's readings, header and
night log, and the morning report's section.

The fixture files are real rows of the enclosure's log (MINERVA,
2026-12-06/07 UTC), byte for byte: quoted date and time, CRLF, NaN for the
disabled sensors and the controller sensor (the enclosure was not heating).
Nothing here reads the real log.
"""

from __future__ import annotations

import datetime
import json
import shutil
import stat
from pathlib import Path

import pytest

from robofast.devices.kiwispec_service import KiwiSpec, KiwiSpecConfig, KiwiSpecServer
from robofast.devices.thermal_enclosure import (
    EnclosureLogError,
    ThermalEnclosure,
    ThermalEnclosureConfig,
    checks,
    column_key,
    main,
    parse,
    snapshot,
)
from robofast.morning import build_report, gather, render_markdown

DATA = Path(__file__).parent / "data" / "thermal_enclosure"
DEC06 = "Thermal Enclosure Log 2026-12-06 UTC.csv"
DEC07 = "Thermal Enclosure Log 2026-12-07 UTC.csv"
UTC = datetime.UTC


def at(day: int, hh: int, mm: int, ss: int = 0) -> datetime.datetime:
    return datetime.datetime(2026, 12, day, hh, mm, ss, tzinfo=UTC)


def text(name: str) -> str:
    return (DATA / name).read_bytes().decode()


def reader(d: Path, now: datetime.datetime, **over) -> ThermalEnclosure:
    cfg = ThermalEnclosureConfig.from_dict({"dir": str(d), **over})
    return ThermalEnclosure(cfg, now=lambda: now)


# -- the parser -------------------------------------------------------------------------


def test_parses_real_rows_by_column_name():
    rows = parse(text(DEC07))
    assert [r.time for r in rows] == [at(7, 0, 0, 1), at(7, 0, 0, 6), at(7, 0, 0, 11)]
    v = rows[0].values
    assert v["setpoint"] == 25.0
    assert v["outside_avg"] == 16.4873
    assert v["inside_avg"] == 17.5962
    assert v["air_avg"] == 18.873
    assert v["controller"] is None  # NaN: the controller sensor (not heating)
    assert v["enc1_1"] == 15.49
    assert v["enc1_4"] is None and v["spare_2"] is None  # disabled sensors
    assert v["enc3_2"] == 18.7330
    assert len(v) == 17  # every "... Temperature" column, none of Date/Time/Time System
    # The full names, whitespace normalized ("Air enclosure  right").
    assert rows[0].labels["enc2_1"] == "ENC 2-1 Air enclosure right"
    assert rows[0].labels["enc3_1"] == "ENC3-1 Collimator Mount VAC"


def test_column_keys():
    assert column_key("Average Inside Temperature") == "inside_avg"
    assert column_key("ENC 2-1 Air enclosure  right Temperature") == "enc2_1"
    assert column_key("ENC3-2 Collimator Optic VAC Temperature") == "enc3_2"
    assert column_key("Spare 1 Temperature") == "spare_1"
    assert column_key("Bench Top Temperature") == "bench_top"


def test_partial_and_malformed_lines_are_skipped():
    full = text(DEC07)
    # The application is writing the last line: no line end yet.
    cut = full[: full.rindex("\r\n") + 2] + "'2026-12-07','00:00:16',UTC,25.0,16.48"
    assert parse(cut)[-1].time == at(7, 0, 0, 11)
    # A truncated line in the middle, a garbled date, a non-UTC row, and a
    # second copy of the header.
    lines = full.split("\r\n")
    header = lines[0]
    junk = [
        "'2026-12-07','00:00:12',UTC,25.0",
        lines[1].replace("2026-12-07", "2026-13-07"),
        lines[1].replace(",UTC,", ",MST,"),
        header,
    ]
    rows = parse("\r\n".join([header, *junk, lines[2]]) + "\r\n")
    assert [r.time for r in rows] == [at(7, 0, 0, 6)]


def test_header_changes_map_by_name():
    """A column moved, one removed and one added: each value follows its name."""
    hdr = (
        "Date,Time,Time System,Average Inside Temperature,New Probe Temperature,"
        "Enclosure Setpoint Temperature\n"
    )
    rows = parse(hdr + "'2026-12-07','01:02:03',UTC,17.5,NaN,25.0\n")
    assert rows[0].values == {"inside_avg": 17.5, "new_probe": None, "setpoint": 25.0}
    snap = snapshot(rows[0])
    assert snap["outside_avg"] is None and snap["inside_minus_setpoint"] == -7.5
    assert snap["sensors"] == {"new_probe": None}


def test_no_header_is_an_error():
    with pytest.raises(EnclosureLogError, match="no header"):
        parse("'2026-12-07','01:02:03',UTC,17.5\n")


# -- the reader -------------------------------------------------------------------------


def test_reads_todays_newest_row(tmp_path):
    for n in (DEC06, DEC07):
        shutil.copy(DATA / n, tmp_path / n)
    snap = reader(tmp_path, at(7, 0, 1)).read_sync()
    assert snap[0].time == at(7, 0, 0, 11) and snap[1] == DEC07


def test_day_rollover_reads_yesterday_until_today_has_a_row(tmp_path):
    shutil.copy(DATA / DEC06, tmp_path / DEC06)
    te = reader(tmp_path, at(7, 0, 0, 3))
    # Today's file not there yet: yesterday's newest row.
    row, name = te.read_sync()
    assert (row.time, name) == (at(6, 23, 59, 56), DEC06)
    # Today's file has only its header so far: still yesterday's.
    (tmp_path / DEC07).write_bytes(text(DEC07).split("\r\n")[0].encode() + b"\r\n")
    assert te.read_sync()[0].time == at(6, 23, 59, 56)
    # Its first row arrives.
    shutil.copy(DATA / DEC07, tmp_path / DEC07)
    assert te.read_sync()[0].time == at(7, 0, 0, 11)


def test_neither_file_is_an_error(tmp_path):
    with pytest.raises(EnclosureLogError, match=r"missing.*missing"):
        reader(tmp_path, at(7, 12, 0)).read_sync()


def test_reads_only_the_end_of_a_long_file(tmp_path):
    lines = text(DEC07).split("\r\n")
    body = []
    for i in range(2000):  # about 2 h of rows, ~400 kB
        t = at(7, 0, 0) + datetime.timedelta(seconds=5 * i)
        body.append(lines[1].replace("'00:00:01'", f"'{t:%H:%M:%S}'"))
    (tmp_path / DEC07).write_bytes(("\r\n".join([lines[0], *body]) + "\r\n").encode())
    row, _ = reader(tmp_path, at(7, 3, 0), tail_bytes=1024).read_sync()
    assert row.time == at(7, 0, 0) + datetime.timedelta(seconds=5 * 1999)
    assert row.values["inside_avg"] == 17.5962


def fake_ssh(tmp_path: Path) -> list[str]:
    """An ``ssh`` that drops its options and host and runs the remote
    command here (a local shell)."""
    p = tmp_path / "fake-ssh"
    p.write_text(
        '#!/bin/sh\nwhile [ "$1" = "-o" ]; do shift 2; done\n'
        'echo "$1" >> "$(dirname "$0")/hosts"\nshift\nexec sh -c "$1"\n'
    )
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return [str(p)]


def test_reads_through_ssh(tmp_path):
    logs = tmp_path / "thermal log"  # a space, as the real file names have
    logs.mkdir()
    shutil.copy(DATA / DEC06, logs / DEC06)
    cfg = {"ssh": "gateway", "ssh_command": fake_ssh(tmp_path), "tail_lines": 3}
    te = reader(logs, at(7, 0, 0, 3), **cfg)
    # Today's file is missing on the remote host (exit 3): yesterday's.
    assert te.read_sync()[0].time == at(6, 23, 59, 56)
    shutil.copy(DATA / DEC07, logs / DEC07)
    assert te.read_sync()[0].time == at(7, 0, 0, 11)
    assert (tmp_path / "hosts").read_text().split() == ["gateway"] * 3


def test_ssh_failure_is_an_error(tmp_path):
    p = tmp_path / "bad-ssh"
    p.write_text("#!/bin/sh\necho 'Permission denied (publickey).' >&2\nexit 255\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    te = reader(tmp_path, at(7, 1, 0), ssh="gateway", ssh_command=[str(p)])
    with pytest.raises(EnclosureLogError, match="ssh exit 255: Permission denied"):
        te.read_sync()


async def test_async_read_and_a_stuck_read(tmp_path, monkeypatch):
    shutil.copy(DATA / DEC07, tmp_path / DEC07)
    te = reader(tmp_path, at(7, 0, 1), timeout=0.05)
    snap = await te.read()
    assert snap["time"] == at(7, 0, 0, 11).isoformat() and snap["file"] == DEC07
    # A read that hangs (a hung mount) times out; no second read starts
    # while it is still running.
    import threading

    release = threading.Event()
    monkeypatch.setattr(te, "read_sync", lambda: release.wait(10))
    monkeypatch.setattr(te.config, "timeout", -4.9)  # the bound is timeout + 5 s
    with pytest.raises(EnclosureLogError, match="timed out"):
        await te.read()
    with pytest.raises(EnclosureLogError, match="still stuck"):
        await te.read()
    release.set()


def test_config_is_checked():
    with pytest.raises(ValueError, match="'dir'"):
        ThermalEnclosureConfig.from_dict({})
    with pytest.raises(ValueError, match="unknown keys"):
        ThermalEnclosureConfig.from_dict({"dir": "/x", "port": 2056})
    with pytest.raises(ValueError, match="tolerance"):
        ThermalEnclosureConfig.from_dict({"dir": "/x", "tolerance": 0})
    with pytest.raises(ValueError, match="date"):
        ThermalEnclosureConfig.from_dict({"dir": "/x", "file_pattern": "log.csv"})


# -- the warnings -----------------------------------------------------------------------


def cfg(**over) -> ThermalEnclosureConfig:
    return ThermalEnclosureConfig.from_dict({"dir": "/x", **over})


def test_warnings_stale_and_off_setpoint():
    snap = snapshot(parse(text(DEC07))[-1])  # inside 17.6 C, set point 25 C
    w = checks(snap, cfg(), at(7, 0, 1))
    assert len(w) == 1 and "off by -7.40 C > 1 C" in w[0]
    w = checks(snap, cfg(tolerance=10, stale_after=300), at(7, 0, 6))
    assert len(w) == 1 and "stale" in w[0] and "(6 min old, limit 5 min)" in w[0]
    assert checks(snap, cfg(tolerance=10), at(7, 0, 9)) == []
    # Inside average or set point NaN: unknown, a warning too.
    nan = snap | {"inside_avg": None, "inside_minus_setpoint": None}
    assert checks(nan, cfg(), at(7, 0, 1)) == [
        "thermal enclosure inside average or set point unknown (NaN)"
    ]
    assert checks(None, cfg(), at(7, 0, 1)) == []


def test_once_from_the_command_line(tmp_path, capsys):
    """``python -m robofast.devices.thermal_enclosure --config kiwispec.json``
    reads once and prints the reading and its warnings (exit 1 with any)."""
    now = datetime.datetime.now(UTC) - datetime.timedelta(seconds=30)
    header, row = text(DEC07).split("\r\n")[:2]
    row = row.replace("'2026-12-07','00:00:01'", f"'{now:%Y-%m-%d}','{now:%H:%M:%S}'")
    name = f"Thermal Enclosure Log {now:%Y-%m-%d} UTC.csv"
    (tmp_path / name).write_text(f"{header}\r\n{row}\r\n")
    conf = tmp_path / "kiwispec.json"
    conf.write_text(json.dumps({"thermal_enclosure": {"dir": str(tmp_path), "tolerance": 10}}))
    assert main(["--config", str(conf)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["warnings"] == [] and out["reading"]["inside_avg"] == 17.5962
    conf.write_text(json.dumps({"dir": str(tmp_path)}))  # the section alone
    assert main(["--config", str(conf)]) == 1  # 7.4 C off the set point
    assert "off by" in json.loads(capsys.readouterr().out)["warnings"][0]


# -- the KiwiSpec service ---------------------------------------------------------------


def service(tmp_path: Path, now: datetime.datetime, **over) -> KiwiSpec:
    conf = KiwiSpecConfig.from_dict(
        {
            "spectrograph": {"host": "127.0.0.1", "port": 1},
            "camera": {"host": "127.0.0.1", "port": 2},
            "telescopes": ["T1"],
            "site": {"timezone": "America/Phoenix", "night_rollover_hour": 12},
            "thermal_enclosure": {"dir": str(tmp_path), **over},
        }
    )
    k = KiwiSpecServer(conf).kiwispec
    assert k.enclosure is not None
    k.enclosure.now = lambda: now
    return k


async def test_service_status_warnings_and_night_log(tmp_path):
    shutil.copy(DATA / DEC06, tmp_path / DEC06)
    logs = tmp_path / "logs"
    k = service(tmp_path, at(7, 0, 0, 3), log_dir=str(logs))
    await k.read_enclosure()
    st = k.status()
    r = st["readings"]["thermal_enclosure"]
    assert r["error"] is None
    v = r["value"]
    assert v["setpoint"] == 25.0 and v["inside_avg"] == 17.6 and v["controller"] is None
    assert v["sensors"]["enc2_2"] == 15.065 and v["labels"]["enc2_2"].startswith("ENC 2-2")
    # Warnings only: inside is 7.4 C below the set point. Never an alarm.
    assert any("thermal enclosure inside average 17.6 C" in w for w in st["warnings"])
    assert not any("thermal" in a for a in st["alarms"])
    # The night's log (MST night of 12-06): one line per new row.
    path = logs / "n20261206" / "thermal_enclosure.jsonl"
    await k.read_enclosure()  # the same row again: not logged twice
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    assert len(lines) == 1 and lines[0]["inside_avg"] == 17.6 and "labels" not in lines[0]
    assert any("off by" in w for w in lines[0]["warnings"])
    shutil.copy(DATA / DEC07, tmp_path / DEC07)
    await k.read_enclosure()
    assert len(path.read_text().splitlines()) == 2


async def test_service_read_failure_is_a_warning(tmp_path):
    k = service(tmp_path, at(7, 0, 0, 3))
    await k.read_enclosure()  # no file at all
    st = k.status()
    assert st["readings"]["thermal_enclosure"]["error"].startswith("EnclosureLogError")
    assert any(w.startswith("thermal_enclosure: EnclosureLogError") for w in st["warnings"])
    assert not any("thermal" in a for a in st["alarms"])


async def test_frame_gets_the_reading_and_header_keys_only_when_fresh(tmp_path):
    shutil.copy(DATA / DEC07, tmp_path / DEC07)
    k = service(tmp_path, at(7, 0, 1))
    await k.read_enclosure()
    enc = k._enclosure_frame()
    assert enc["inside_avg"] == 17.5982 and enc["age_s"] == 49.0 and "labels" not in enc
    h = json.loads(KiwiSpec._header(header_result(thermal_enclosure=enc)))
    assert h["ENCSETP"] == [25.0, "Thermal enclosure set point (C)"]
    assert h["ENCTIN"][0] == 17.5982 and h["ENCTAIR"][0] == 18.875
    assert h["ENCTOUT"][0] == 16.4867
    # Stale: never written; the keywords say UNKNOWN.
    k.enclosure.now = lambda: at(7, 1, 0)
    assert k._enclosure_frame() is None
    h = json.loads(KiwiSpec._header(header_result(thermal_enclosure=None)))
    assert h["ENCSETP"][0] == "UNKNOWN" and h["ENCTIN"][0] == "UNKNOWN"
    # Not configured: no keywords at all (the header is as before).
    assert "ENCSETP" not in json.loads(KiwiSpec._header(header_result()))


def test_service_config_checks_the_section():
    base = {
        "spectrograph": {"host": "127.0.0.1", "port": 1},
        "camera": {"host": "127.0.0.1", "port": 2},
        "telescopes": ["T1"],
    }
    with pytest.raises(ValueError, match="thermal_enclosure"):
        KiwiSpecConfig.from_dict(base | {"thermal_enclosure": {"dir": "/x", "bogus": 1}})
    assert KiwiSpecServer(KiwiSpecConfig.from_dict(base)).kiwispec.enclosure is None


def header_result(**over) -> dict:
    """A frame result as :meth:`KiwiSpec._take` makes it, for ``_header``."""
    return {
        "kind": "science",
        "object": "X",
        "ended_by": "time",
        "flux_source": "none",
        "expmeter_counts": None,
        "fau_counts": None,
        "target_counts": None,
        "flux_midpoint_jd": None,
        "iodine": {"mm": 11.0, "name": "in", "requested": "in"},
        "telescopes": ["T1"],
        "targets": {"T1": {"n": 1}},
        **over,
    }


# -- the morning report -----------------------------------------------------------------


def test_morning_report_section(tmp_path):
    night = tmp_path / "data" / "kiwispec" / "n20261206"
    night.mkdir(parents=True)
    rows = []
    for i, inside in enumerate((24.6, 25.3, 17.6)):
        rows.append(
            {
                "time": (at(7, 3, 0) + datetime.timedelta(minutes=i)).isoformat(),
                "setpoint": 25.0,
                "inside_avg": inside,
                "air_avg": 19.0,
                "outside_avg": 16.5,
                "controller": None,
                "inside_minus_setpoint": round(inside - 25.0, 4),
                "warnings": (
                    ["thermal enclosure inside average 17.6 C, set point 25.0 C (off by -7.40 C)"]
                    if i == 2
                    else ["thermal enclosure inside average or set point unknown (NaN)"]
                    if i == 0
                    else []
                ),
            }
        )
    (night / "thermal_enclosure.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    rep = build_report(gather("n20261206", tmp_path / "data"))
    te = rep["thermal_enclosure"]
    assert te["samples"] == 3 and te["off_setpoint_samples"] == 1
    assert te["worst_inside_minus_setpoint"] == -7.4
    assert te["inside_avg"] == {"min": 17.6, "median": 24.6, "max": 25.3}
    assert te["controller"] == {"min": None, "median": None, "max": None}
    assert te["longest_gap_minutes"] == 1.0
    assert any("thermal enclosure off its set point" in x for x in rep["qa"]["look_at"])
    md = render_markdown(rep)
    assert "## Thermal enclosure" in md and "| inside_avg | 17.6 | 24.6 | 25.3 |" in md


def test_morning_report_without_the_enclosure(tmp_path):
    rep = build_report(gather("n20261206", tmp_path))
    assert rep["thermal_enclosure"] is None
    assert "Thermal enclosure" not in render_markdown(rep)
