"""The night telemetry recorder (robofast/telemetry.py, docs/telemetry.md):
the line format, an unreachable and a slow source, the night rollover, the
gzip append surviving a crash and a reopen, the weather file's cadence and
the size of a line.

The sources are fakes: the supervisor, weather bridge, guider and
spectrograph behind an ``httpx.MockTransport``, a sequencer status snapshot
written as a file, and for the slow source a loopback server that answers
after the read bound.
"""

from __future__ import annotations

import asyncio
import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from robofast.console.aggregate import Aggregator
from robofast.registry import Telemetry
from robofast.telemetry import (
    Recorder,
    TelemetryConfig,
    gzip_valid_length,
    load,
    main,
    night_rule,
    read_lines,
)
from tests.core.test_console import GUIDER, SPECTROGRAPH, SUPERVISOR, WEATHER

#: A night at MINERVA's rule (America/Phoenix, rollover at local noon).
EVENING = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)  # 20:00 MST on 12-11


def registry(now: datetime) -> dict:
    def v(value, unit="", stale=False):
        return {
            "value": value,
            "unit": unit,
            "measured": now.isoformat(),
            "age": 1.0,
            "stale": stale,
        }

    return {
        "site.latitude": v(31.68, "deg"),
        "software.version": v("v1.2.3"),
        "enclosure.shutter": v("OPEN"),
        "weather.temperature": v(5.123456789, "C"),
        "t1.tel.alt": v(61.23456789, "deg"),
        "t1.tel.az": v(181.5, "deg"),
        "t1.tel.tracking": v(True),
        "t1.tel.driverinfo": v("PWI2 bridge " * 20),
        "t1.focuser.position": v(4321, "step"),
        "t1.focuser.temperature": v(3.2, "C", stale=True),
        "t1.camera.name": v("FLI"),
        "t1.camera.readout_modes": v(["a", "b"]),
        "t1.guide_rms_arcsec": v(0.41, "arcsec"),
        "t2.tel.alt": v(45.0, "deg"),
    }


def write_status(path: Path, now: datetime, values: dict | None = None) -> None:
    path.write_text(
        json.dumps(
            {
                "time": now.isoformat(),
                "max_age": 1e9,  # never stale in a test
                "sequencer": "aqawan1",
                "generation": 3,
                "quarantined": False,
                "needs_operator": False,
                "telescopes": {
                    "t1": {
                        "state": "observing",
                        "exposing": True,
                        "consecutive_errors": 0,
                        "current": {"request": 17, "observation": "HD 1", "started": "x"},
                        "alarms": [],
                        "incidents": [],
                    },
                    "t2": {"state": "idle", "exposing": False, "alarms": [], "incidents": []},
                },
                "timeline": [{"t": "x", "kind": "noise"}] * 50,
                "values": registry(now) if values is None else values,
            }
        )
    )


class Sources:
    """The HTTP sources; ``down`` hosts refuse connections."""

    def __init__(self) -> None:
        self.down: set[str] = set()
        self.methods: list[str] = []
        self.weather = json.loads(json.dumps(WEATHER))
        self.spectrograph = json.loads(json.dumps(SPECTROGRAPH))
        self.spectrograph["readings"].update(
            {
                "spec_pressure": {"value": 0.00412, "error": None, "at": 1.0},
                "chiller": {"value": {"temp": 14.97, "setpoint": 15.0, "fault": None}},
                "thermal_enclosure": {
                    "value": {
                        "inside_avg": 20.01,
                        "sensors": {"a": 19.9, "b": 20.1},
                        "labels": {"a": "long label"},
                        "file": "/x",
                    }
                },
            }
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.methods.append(request.method)
        host = request.url.host
        if host in self.down:
            raise httpx.ConnectError("down", request=request)
        doc = {
            "sup.test": SUPERVISOR,
            "wx.test": self.weather,
            "guider.test": GUIDER,
            "spec.test": self.spectrograph,
        }.get(host)
        if doc is None:
            raise httpx.ConnectError("no such host", request=request)
        return httpx.Response(200, json=doc)


def write_config(tmp: Path, guider: str = "http://guider.test") -> Path:
    enclosure = {
        "name": "aqawan1",
        "supervisor_url": "http://sup.test",
        "site": {"latitude": 31.68, "longitude": -110.88, "timezone": "America/Phoenix"},
        "devices": {"safetymonitor": "wx.test:80"},
        "telescopes": {
            "t1": {"telescope": "127.0.0.1:9/0", "camera": "127.0.0.1:9/0", "guider": guider},
            "t2": {"telescope": "127.0.0.1:9/0", "camera": "127.0.0.1:9/0"},
        },
        "status_file": "seq-status.json",
    }
    (tmp / "aqawan1.json").write_text(json.dumps(enclosure))
    console = {
        "tokens": "tokens.json",
        "status_timeout": 0.5,
        "enclosures": {"aqawan1": {"config": "aqawan1.json", "spectrograph": "http://spec.test"}},
        "telemetry": {"night_dir": "nights", "interval": 10, "weather_interval": 60},
    }
    (tmp / "console.json").write_text(json.dumps(console))
    return tmp / "console.json"


class Clock:
    def __init__(self, t: datetime) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t


@pytest.fixture
async def rig(tmp_path):
    made = []

    def build(**kw):
        path = write_config(tmp_path, **kw)
        config, enclosures, timeout, _disk = load(path)
        sources = Sources()
        http = httpx.AsyncClient(transport=httpx.MockTransport(sources.handler))
        made.append(http)
        agg = Aggregator(enclosures, http, timeout=timeout, record_lines=0, timeline_entries=0)
        clock = Clock(EVENING)
        rec = Recorder(agg, config, night_rule(enclosures), now=clock)
        write_status(tmp_path / "seq-status.json", EVENING)
        return rec, sources, clock

    yield build
    for http in made:
        await http.aclose()


def telemetry_file(tmp: Path, night: str = "n20261211") -> Path:
    return tmp / "nights" / f"telemetry-{night}.jsonl.gz"


async def test_line_format(rig, tmp_path):
    rec, sources, _ = rig()
    line = await rec.tick(mono=0.0)
    assert set(sources.methods) == {"GET"}  # reads only
    [stored] = read_lines(telemetry_file(tmp_path))
    assert stored == line
    assert stored["night"] == "n20261211" and stored["v"] == 1
    enc = stored["enc"]["aqawan1"]
    assert enc["sup"]["ok"] and enc["sup"]["shutter"] == "OPEN"
    assert enc["sup"]["lease"]["id"] == 7 and "token" not in enc["sup"]["lease"]
    assert enc["wx"]["bridge"] == {
        "ok": True,
        "safe": True,
        "state": "safe",
        "would_close": ["rain (shadow)"],
    }
    assert enc["seq"]["running"] and enc["seq"]["generation"] == 3
    t1 = enc["tel"]["t1"]
    assert t1["state"] == "observing"
    assert t1["current"] == {"request": 17, "observation": "HD 1"}
    # The registry: every reading of the telescope, rounded; static and
    # bulky values left out; stale ones listed.
    assert t1["values"] == {
        "tel.alt": 61.2346,
        "tel.az": 181.5,
        "tel.tracking": True,
        "focuser.position": 4321,
        "focuser.temperature": 3.2,
        "guide_rms_arcsec": 0.41,
    }
    assert t1["stale"] == ["focuser.temperature"]
    assert enc["values"] == {"enclosure.shutter": "OPEN", "weather.temperature": 5.12346}
    assert t1["guider"]["ok"] and t1["guider"]["state"] == "guiding"
    assert t1["guider"]["tm"]["residual_rms"] == 0.31
    assert "guider" not in enc["tel"]["t2"]  # none configured
    spec = enc["spec"]
    assert spec["ok"] and spec["job"]["phase"] == "exposing"
    assert spec["readings"]["spec_pressure"] == 0.00412
    assert spec["readings"]["chiller.temp"] == 14.97
    assert spec["readings"]["thermal_enclosure.sensors.b"] == 20.1
    assert "thermal_enclosure.labels.a" not in spec["readings"]
    # Alarms: ids every line, each text once per file.
    assert enc["alarms"] and set(enc["alarms"]) == set(stored["alarm_text"])
    assert "timeline" not in json.dumps(stored)
    second = await rec.tick(mono=10.0)
    assert second["enc"]["aqawan1"]["alarms"] == enc["alarms"]
    assert "alarm_text" not in second


async def test_values_published_between_events_are_recorded(rig, tmp_path, make_rig):
    """The PWI report (the sequencer's periodic read) and the PAC's
    readings (from the supervisor's status) reach the telemetry line through
    the sequencer's registry."""
    rec, _, _ = rig()
    seq = make_rig().sequencer
    seq._publish_pwi_report(
        "t1",
        {
            "pwi": {"alt_deg": 50.0, "az_deg": 90.0, "tracking": True, "rotator_mech_deg": 12.5},
            "rms_error_arcsec": {"alt": 0.4, "az": 0.9},
            "ota": {"m1_temp": 4.5, "fans_on": True},
        },
    )

    class Sup:
        def status(self) -> dict:
            pac = {"temperatures": {"encl": 12.0}, "humidity": 35.0, "doors": {"panel": "OPEN"}}
            return {"shutter": "CLOSED", "safe": True, "pac": {**pac, "op_mode": "AUTO", "age": 1}}

    await Telemetry(seq.registry, supervisor=Sup()).poll_enclosure()
    write_status(tmp_path / "seq-status.json", EVENING, seq.registry.as_json(EVENING))
    enc = (await rec.tick(mono=0.0))["enc"]["aqawan1"]
    assert enc["tel"]["t1"]["values"] == {
        "tel.alt": 50.0,
        "tel.az": 90.0,
        "tel.tracking": True,
        "mount.alt_rms_error_arcsec": 0.4,
        "mount.azm_rms_error_arcsec": 0.9,
        "rotator.pwi_mechanical": 12.5,
        "ota.m1_temp": 4.5,
        "ota.fans_on": True,
    }
    assert enc["values"] == {
        "enclosure.shutter": "CLOSED",
        "enclosure.safe": True,
        "enclosure.temp.encl": 12.0,
        "enclosure.humidity": 35.0,
        "enclosure.door.panel": "OPEN",
        "enclosure.op_mode": "AUTO",
    }


async def test_unreachable_source_is_recorded(rig, tmp_path):
    rec, sources, _ = rig()
    sources.down |= {"sup.test", "guider.test", "spec.test", "wx.test"}
    (tmp_path / "seq-status.json").unlink()
    line = await rec.tick(mono=0.0)
    enc = line["enc"]["aqawan1"]
    assert enc["sup"] == {"ok": False}
    assert enc["wx"]["bridge"] == {"ok": False}
    assert enc["tel"]["t1"]["guider"] == {"ok": False}
    assert enc["spec"] == {"ok": False}
    assert enc["seq"]["running"] is False
    texts = " ".join(t[2] for t in line["alarm_text"].values())
    assert "supervisor unreachable" in texts and "ConnectError" in texts
    [wx] = read_lines(tmp_path / "nights" / "weather-n20261211.jsonl")
    assert wx["enc"]["aqawan1"]["bridge"] == {"ok": False}


async def test_slow_source_is_bounded(rig, tmp_path):
    """A guider that answers after the read bound is recorded unreachable,
    and the snapshot still comes within the bound."""
    release = asyncio.Event()

    async def slow(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        try:
            await asyncio.wait_for(release.wait(), 5.0)
        except TimeoutError:
            pass
        writer.close()

    server = await asyncio.start_server(slow, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        rec, _sources, _ = rig(guider=f"http://127.0.0.1:{port}")
        # The guider goes over a real socket; the rest stays on the fakes.
        real = httpx.AsyncClient(trust_env=False)
        fake = rec.aggregator.http

        class Split:
            async def get(self, url, **kw):
                if "127.0.0.1" in str(url):
                    return await real.get(url, **kw)
                return await fake.get(url, **kw)

        rec.aggregator.http = Split()
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        line = await rec.tick(mono=0.0)
        took = loop.time() - t0
        assert took < 2.0  # status_timeout 0.5
        t1 = line["enc"]["aqawan1"]["tel"]["t1"]
        assert t1["guider"] == {"ok": False}
        assert line["enc"]["aqawan1"]["sup"]["ok"]  # the rest is unaffected
        await real.aclose()
    finally:
        release.set()
        server.close()
        await server.wait_closed()


async def test_a_failed_snapshot_is_a_line(tmp_path):
    class Broken:
        async def collect(self):
            raise RuntimeError("boom")

    class Hangs:
        async def collect(self):
            await asyncio.sleep(60)

    config = TelemetryConfig(night_dir=str(tmp_path), snapshot_timeout=0.2)
    rule = night_rule({})
    for agg, text in ((Broken(), "boom"), (Hangs(), "TimeoutError")):
        rec = Recorder(agg, config, rule, now=Clock(EVENING))
        line = await rec.tick(mono=0.0)
        assert text in line["error"]
    assert len(read_lines(tmp_path / "telemetry-n20261211.jsonl.gz")) == 2  # UTC, noon rollover


async def test_night_rollover(rig, tmp_path):
    rec, _, clock = rig()
    clock.t = datetime(2026, 12, 12, 18, 59, 50, tzinfo=UTC)  # 11:59:50 MST
    a = await rec.tick(mono=0.0)
    clock.t = datetime(2026, 12, 12, 19, 0, 0, tzinfo=UTC)  # local noon
    b = await rec.tick(mono=10.0)
    assert (a["night"], b["night"]) == ("n20261211", "n20261212")
    assert len(read_lines(telemetry_file(tmp_path, "n20261211"))) == 1
    assert len(read_lines(telemetry_file(tmp_path, "n20261212"))) == 1
    # Each new file names its alarms again.
    assert "alarm_text" in a and "alarm_text" in b
    # The weather file rolls over with it (the first line of a night is due).
    assert (tmp_path / "nights" / "weather-n20261211.jsonl").exists()


async def test_gzip_append_survives_reopen_and_crash(rig, tmp_path):
    rec, _, _clock = rig()
    for i in range(3):
        await rec.tick(mono=10.0 * i)
    path = telemetry_file(tmp_path)
    # A crash in the middle of the next member.
    whole = path.read_bytes()
    member = gzip.compress(b'{"partial": true}\n')
    path.write_bytes(whole + member[: len(member) // 2])
    assert gzip_valid_length(path.read_bytes()) == len(whole)
    # A new process appends: the partial member is cut off first.
    rec2, _, _ = rig()
    await rec2.tick(mono=0.0)
    lines = read_lines(path)
    assert len(lines) == 4 and all("partial" not in x for x in lines)
    # The standard tools read it as one stream.
    assert len(gzip.decompress(path.read_bytes()).splitlines()) == 4
    # The weather file's partial last line is cut the same way.
    wpath = tmp_path / "nights" / "weather-n20261211.jsonl"
    wpath.write_bytes(wpath.read_bytes() + b'{"t": "cut')
    rec3, _, _ = rig()
    await rec3.tick(mono=0.0)
    assert len(read_lines(wpath)) == 3  # rec, rec2, rec3: one each (first tick)


async def test_weather_cadence(rig, tmp_path):
    rec, _sources, _ = rig()
    for i in range(19):  # 0..180 s every 10 s
        await rec.tick(mono=10.0 * i)
    wx = read_lines(tmp_path / "nights" / "weather-n20261211.jsonl")
    assert len(wx) == 4  # at 0, 60, 120, 180 s
    assert len(read_lines(telemetry_file(tmp_path))) == 19
    bridge = wx[0]["enc"]["aqawan1"]["bridge"]
    assert bridge["ok"] and bridge["safe"] is True and bridge["limits"] == "close"
    assert bridge["reasons"] == ["would close: rain (shadow)"]
    src = bridge["sources"]["ridge"]
    assert src["state"] == "safe" and src["values"]["wind_speed"] == 4.5
    assert wx[0]["enc"]["aqawan1"]["safe"] is True  # the supervisor's verdict


def test_weather_same_bridge_once():
    from robofast.telemetry import weather_line

    b = {"reachable": True, "safe": True, "sources": {"s": {"values": {"x": 1.0}}}}
    doc = {
        "time": "t",
        "enclosures": {
            "a1": {"weather": {"safe": True, "bridge": b}},
            "a2": {"weather": {"safe": True, "bridge": dict(b)}},
        },
    }
    line = weather_line(doc, "n1")
    assert line["enc"]["a2"]["bridge"] == {"ok": True, "same_as": "a1"}
    assert line["enc"]["a1"]["bridge"]["sources"]["s"]["values"] == {"x": 1.0}


async def test_line_size(rig, tmp_path):
    """A line stays small: under 4 kB of JSON, under 1.5 kB on disk."""
    rec, _, _ = rig()
    await rec.tick(mono=0.0)
    second = await rec.tick(mono=10.0)
    raw = json.dumps(second, separators=(",", ":")).encode()
    assert len(raw) < 4000, len(raw)
    on_disk = telemetry_file(tmp_path).stat().st_size
    assert on_disk / 2 < 1500, on_disk


async def test_run_loop_and_stop(rig, tmp_path):
    rec, _, _ = rig()
    rec.config.interval = 0.05
    stop = asyncio.Event()
    task = asyncio.create_task(rec.run(stop))
    await asyncio.sleep(0.3)
    stop.set()
    await asyncio.wait_for(task, 2.0)
    assert 3 <= rec.snapshots <= 8


def test_load_one_enclosure_config(tmp_path, monkeypatch):
    write_config(tmp_path)
    monkeypatch.chdir(tmp_path.parent)  # a relative path to the config
    _, enclosures, _, _ = load(Path(tmp_path.name) / "aqawan1.json", {"night_dir": "n"})
    assert enclosures["aqawan1"].status_file == tmp_path / "seq-status.json"
    config, enclosures, _timeout, _ = load(
        tmp_path / "aqawan1.json", {"night_dir": str(tmp_path / "n")}
    )
    assert list(enclosures) == ["aqawan1"] and config.interval == 10.0
    assert str(night_rule(enclosures)).startswith("America/Phoenix")
    with pytest.raises(ValueError, match="night_dir"):
        load(tmp_path / "aqawan1.json")
    bad = json.loads((tmp_path / "console.json").read_text())
    bad["telemetry"]["nope"] = 1
    (tmp_path / "bad.json").write_text(json.dumps(bad))
    with pytest.raises(ValueError, match="unknown keys"):
        load(tmp_path / "bad.json")


def test_console_accepts_telemetry_section(tmp_path):
    from robofast.console.server import load_console_config

    config, _, _ = load_console_config(write_config(tmp_path))
    assert config.telemetry["night_dir"] == "nights"


def test_once_prints_a_line(tmp_path, capsys):
    """``--once`` with every source down still prints a line (no hosts
    resolve: the fake names fail at once)."""
    path = write_config(tmp_path)
    write_status(tmp_path / "seq-status.json", datetime.now(UTC) - timedelta(seconds=1))
    main(["--config", str(path), "--once", "--log-level", "ERROR"])
    line = json.loads(capsys.readouterr().out)
    assert line["enc"]["aqawan1"]["sup"] == {"ok": False}
    assert line["enc"]["aqawan1"]["seq"]["running"] is True
    assert not (tmp_path / "nights").exists()
