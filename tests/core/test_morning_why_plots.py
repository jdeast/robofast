"""The morning report's "why unsafe", its times and its plots
(robofast/morning.py, robofast/morning_plots.py; docs/morning_report.md)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

import pytest

from robofast.clock import NightRule
from robofast.morning import build_report, gather, main, notify, render_markdown

NIGHT = "n20261214"
PHOENIX = NightRule.from_site({"timezone": "America/Phoenix"})


def tl(ts: str, source: str, what: str, detail: str = "") -> str:
    return f"{ts},000 INFO robofast.timeline: {source}: {what} {detail}".rstrip()


def weather_line(t: datetime, reasons: list[str], safe: bool = False, **values) -> dict:
    vals = {"wind_gust": 12.0, "humidity": 30.0, "temperature": 4.0, "pressure": 22.6}
    vals.update(values)
    bridge = {
        "ok": True,
        "safe": safe,
        "state": "safe" if safe else "unsafe",
        "limits": "open",
        "reasons": reasons,
        "sources": {
            "redis": {"state": "safe", "reasons": [], "values": vals},
            "cloud": {
                "state": "unsafe" if reasons else "safe",
                "reasons": [r.split(": ", 1)[1] for r in reasons if r.startswith("cloud")],
                "values": {"mearth": -17.8 if reasons else -25.0},
            },
            "sun": {
                "state": "safe",
                "reasons": [],
                "values": {"altitude": 20.0 - (t.hour + 5) % 24 * 4.0},
            },
        },
    }
    return {
        "t": t.isoformat(),
        "night": NIGHT,
        "v": 1,
        "enc": {
            "aqawan1": {"safe": safe, "reason": "SafetyMonitor.IsSafe=False", "bridge": bridge},
            "aqawan2": {"safe": safe, "bridge": {"ok": True, "same_as": "aqawan1"}},
        },
    }


def write_fixture(tmp_path):
    """A night (logs in Phoenix local time, MST = UTC-7) like n20261214:
    a daytime test on aqawan2 after an unsafe verdict at its start, then a
    night on aqawan1 closed by cloud, and aqawan2's idle release."""
    lines = [
        # 11:59 local: the previous night (n20261213), not this report's.
        tl("2026-12-14 11:59:00", "aqawan1", "enclosure_open", "{'lease': 0}"),
        tl("2026-12-14 12:10:28", "aqawan1", "unsafe", "{'reason': 'SafetyMonitor.IsSafe=False'}"),
        tl("2026-12-14 14:25:03", "aqawan2", "unsafe", "{'reason': 'SafetyMonitor.IsSafe=False'}"),
        tl("2026-12-14 14:40:11", "aqawan2", "enclosure_open", "{'lease': 1}"),
        tl("2026-12-14 14:43:26", "aqawan2", "lease_released", "{'lease': 1}"),
        tl("2026-12-14 14:46:25", "aqawan2", "enclosure_closed", "{'took': 48.8}"),
        tl("2026-12-14 17:50:00", "aqawan1", "enclosure_open", "{'lease': 2}"),
        tl("2026-12-14 17:55:00", "aqawan2", "enclosure_open", "{'lease': 3}"),
        tl("2026-12-14 18:00:00", "aqawan1-sequencer", "target_start",
           "{'telescope': 't1', 'target': 'HIP1'}"),
        tl("2026-12-14 18:02:00", "aqawan1-sequencer", "on_target", "{'telescope': 't1'}"),
        tl("2026-12-14 18:04:00", "aqawan1-sequencer", "fau_autofocus",
           "{'telescope': 't1', 'wall': 60.0, 'success': True}"),
        tl("2026-12-14 18:05:00", "aqawan1-sequencer", "guiding", "{'telescope': 't1'}"),
        tl("2026-12-14 18:06:00", "aqawan1-sequencer", "spectrum_started", "{'telescope': 't1'}"),
        tl("2026-12-14 18:36:00", "aqawan1-sequencer", "spectrum_done", "{'telescope': 't1'}"),
        tl("2026-12-14 18:40:00", "aqawan1", "unsafe", "{'reason': 'SafetyMonitor.IsSafe=False'}"),
        tl("2026-12-14 18:40:01", "aqawan1", "lease_revoked",
           "{'lease': 2, 'reason': 'unsafe: SafetyMonitor.IsSafe=False'}"),
        tl("2026-12-14 18:41:00", "aqawan1-sequencer", "telescope_idle", "{'telescope': 't1'}"),
        tl("2026-12-14 18:46:25", "aqawan1", "enclosure_closed", "{'took': 30.0}"),
        tl("2026-12-14 19:24:54", "aqawan2-sequencer", "idle_release",
           "{'gen': 1, 'idle_for': {'t4': 900.0}}"),
        tl("2026-12-14 19:25:30", "aqawan2", "enclosure_closed", "{'took': 30.0}"),
    ]  # fmt: skip
    log = tmp_path / "sup.log"
    log.write_text("\n".join(lines) + "\n")
    # The weather record, UTC, every 60 s from 12:00 to 20:00 local.
    t0 = datetime(2026, 12, 14, 19, 0, tzinfo=UTC)
    rows = []
    for i in range(8 * 60):
        t = t0 + timedelta(seconds=60 * i + 2)
        local_h = (t - timedelta(hours=7)).hour + (t.minute / 60)
        if local_h < 17.5:
            reasons = ["sun: altitude=34.9 > 6 (open limit)"]
        elif 18.6 <= local_h < 19.5:
            reasons = ["cloud: sky(mearth)=-17.8 > -18 (open limit)"]
        else:
            reasons = []
        rows.append(weather_line(t, reasons, safe=not reasons))
    wdir = tmp_path / "telemetry"
    wdir.mkdir()
    (wdir / f"weather-{NIGHT}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (tmp_path / "data").mkdir()
    return log, wdir


def report(tmp_path):
    log, wdir = write_fixture(tmp_path)
    inp = gather(NIGHT, tmp_path / "data", logs=[log], night_rule=PHOENIX, weather=[wdir])
    return inp, build_report(inp)


def test_regression_20261215_close_says_why_unsafe(tmp_path):
    """12-15: the report said a close was for "SafetyMonitor.IsSafe=False";
    JDE wants to know why it was unsafe. The weather bridge's reasons from
    the weather record nearest the unsafe verdict say it."""
    _, rep = report(tmp_path)
    [cloud] = [c for c in rep["enclosure"]["closes"] if c["enclosure"] == "aqawan1"]
    assert cloud["why"] == "lease_revoked: unsafe: SafetyMonitor.IsSafe=False"
    assert cloud["cause"] == ["cloud: sky(mearth)=-17.8 > -18 (open limit)"]
    # The weather interruptions too; aqawan2 reads aqawan1's bridge (same_as).
    first = rep["weather"][0]
    assert first["enclosure"] == "aqawan1" and first["time"] == "2026-12-14T19:10:28+00:00"
    assert first["cause"] == ["sun: altitude=34.9 > 6 (open limit)"]
    assert rep["weather"][1]["enclosure"] == "aqawan2"
    assert rep["weather"][1]["cause"] == ["sun: altitude=34.9 > 6 (open limit)"]
    md = render_markdown(rep)
    assert (
        "- closed 2026-12-15 01:46:25Z (18:46 MST) aqawan1: lease_revoked: unsafe:"
        " SafetyMonitor.IsSafe=False -- weather bridge: cloud: sky(mearth)=-17.8 > -18"
        " (open limit)" in md
    )
    assert (
        "- 2026-12-14 19:10:28Z (12:10 MST) aqawan1: SafetyMonitor.IsSafe=False -- weather"
        " bridge: sun: altitude=34.9 > 6 (open limit)" in md
    )


def test_regression_20261215_cause_needs_a_near_weather_line_and_prefers_the_supervisors(
    tmp_path,
):
    """No weather line within two poll intervals: no cause (not a guess).
    The supervisor's own ``why`` (read when it said unsafe) wins."""
    log, wdir = write_fixture(tmp_path)
    text = log.read_text().replace(
        "18:40:00,000 INFO robofast.timeline: aqawan1: unsafe {'reason': 'SafetyMonitor.IsSafe=False'}",  # noqa: E501
        "18:40:00,000 INFO robofast.timeline: aqawan1: unsafe {'reason': 'SafetyMonitor.IsSafe=False', 'why': ['rain: rain_intensity=0.5 > 0']}",  # noqa: E501
    )
    log.write_text(text)
    inp = gather(NIGHT, tmp_path / "data", logs=[log], night_rule=PHOENIX, weather=[wdir])
    rep = build_report(inp)
    [cloud] = [c for c in rep["enclosure"]["closes"] if c["enclosure"] == "aqawan1"]
    assert cloud["cause"] == ["rain: rain_intensity=0.5 > 0"]
    # Only lines more than 2 minutes away: no cause.
    inp.weather = [w for w in inp.weather if abs(w["_t"].minute - 10) > 3 or w["_t"].hour != 19]
    rep = build_report(inp)
    assert "cause" not in rep["weather"][0]


def test_regression_20261215_closes_are_per_enclosure(tmp_path):
    """12-15: the n20261214 report blamed aqawan2's daytime close (its test
    lease released) on an unsafe verdict from before it opened, and
    aqawan1's dawn close on aqawan2's idle release: the reasons were not
    kept per enclosure."""
    _, rep = report(tmp_path)
    by = {(c["enclosure"], c["time"]): c["why"] for c in rep["enclosure"]["closes"]}
    assert by == {
        ("aqawan2", "2026-12-14T21:46:25+00:00"): "lease_released: lease 1 released by its holder",
        ("aqawan1", "2026-12-15T01:46:25+00:00"): (
            "lease_revoked: unsafe: SafetyMonitor.IsSafe=False"
        ),
        ("aqawan2", "2026-12-15T02:25:30+00:00"): "idle_release: telescopes idle (t4 900 s)",
    }
    assert rep["enclosure"]["by_enclosure"]["aqawan1"]["openings"] == 1
    assert rep["enclosure"]["openings"] == 3


def test_regression_20261215_times_are_utc_and_the_night_starts_at_local_noon(tmp_path):
    """12-15: report times were the logs' naive local (MST) times, read as
    UTC. Every time is now UTC and says so. The night rule's rollover is
    local noon, so 12:10 MST belongs to the night and 11:59 MST does not."""
    _, rep = report(tmp_path)
    times = [w["time"] for w in rep["weather"]] + [c["time"] for c in rep["enclosure"]["closes"]]
    assert all(t.endswith("+00:00") for t in times)
    assert rep["weather"][0]["time"] == "2026-12-14T19:10:28+00:00"  # 12:10:28 MST
    # The 11:59 MST opening is the previous night's.
    assert rep["enclosure"]["by_enclosure"]["aqawan1"]["openings"] == 1
    md = render_markdown(rep)
    assert "Times are UTC (Z); local times (America/Phoenix) in parentheses." in md
    assert "2026-12-14T" not in md.split("## Telescopes")[0]


def test_plots_write_pngs(tmp_path):
    pytest.importorskip("matplotlib")
    from robofast import morning_plots

    inp, _ = report(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    files = morning_plots.write_plots(inp, out)
    names = sorted(p.name for p in files)
    # One weather figure for the site (JDE 12-16: weather is the site's).
    assert names == [f"timeline-{NIGHT}.png", f"weather-{NIGHT}.png"]
    for p in files:
        data = p.read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n" and 1000 < len(data) < 300_000
    # Limits from the reasons the bridge quoted (no --weather-config).
    lims = morning_plots.limits_from_reasons(inp.weather, "aqawan2")
    assert lims[("cloud", "mearth")]["open"] == (None, -18.0)
    # The telescope's states, from the sequencer's events.
    states = morning_plots.telescope_states(inp.events, inp.events[-1]["t"])
    seen = [s for _, _, s in states["t1"]]
    for want in ("slewing", "acquiring", "autofocus", "guiding", "exposing"):
        assert want in seen


def test_plots_with_the_bridge_config(tmp_path):
    pytest.importorskip("matplotlib")
    from robofast import morning_plots

    inp, _ = report(tmp_path)
    static, dynamic = morning_plots.limits_from_config("sites/minerva/weather.yaml")
    assert static[("redis", "wind_gust")] == {"open": (0.0, 35.0), "close": (0.0, 40.0)}
    p = morning_plots.weather_figure(
        inp.weather, "aqawan1", inp.events, tmp_path / "w.png", static=static, dynamic=dynamic
    )
    assert p is not None and p.stat().st_size > 1000


def test_main_links_the_plots_and_attaches_them(tmp_path):
    pytest.importorskip("matplotlib")
    log, wdir = write_fixture(tmp_path)
    site = tmp_path / "enc.json"
    site.write_text(json.dumps({"site": {"timezone": "America/Phoenix"}}))
    got = tmp_path / "sent.json"
    notifier = tmp_path / "notifier.json"
    argv = [sys.executable, "-c", f"import sys; open({str(got)!r}, 'w').write(sys.stdin.read())"]
    notifier.write_text(json.dumps({"sinks": {"cmd": {"type": "command", "argv": argv}}}))
    out = tmp_path / "reports"
    args = ["--night", NIGHT, "--data-root", str(tmp_path / "data"), "--log", str(log),
            "--site-config", str(site), "--weather", str(wdir), "--out", str(out),
            "--notifier", str(notifier)]  # fmt: skip
    assert main(args) == 0
    md = (out / f"report-{NIGHT}.md").read_text()
    assert f"![weather-{NIGHT}](weather-{NIGHT}.png)" in md
    assert f"![timeline-{NIGHT}](timeline-{NIGHT}.png)" in md
    sent = json.loads(got.read_text())
    assert sorted(p.rsplit("/", 1)[1] for p in sent["attachments"]) == [
        f"timeline-{NIGHT}.png",
        f"weather-{NIGHT}.png",
    ]


def test_without_matplotlib_the_report_still_goes_out(tmp_path, monkeypatch):
    log, wdir = write_fixture(tmp_path)
    monkeypatch.setitem(sys.modules, "robofast.morning_plots", None)  # import fails
    out = tmp_path / "reports"
    args = ["--night", NIGHT, "--data-root", str(tmp_path / "data"), "--log", str(log),
            "--weather", str(wdir), "--out", str(out)]  # fmt: skip
    assert main(args) == 0
    md = (out / f"report-{NIGHT}.md").read_text()
    assert "Plots skipped: matplotlib is not installed" in md
    assert not list(out.glob("*.png"))


class FakeSMTP:
    sent: ClassVar[list] = []

    def __init__(self, host, port, timeout, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def ehlo(self):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


async def test_notify_attaches_files_to_the_email(tmp_path, monkeypatch):
    from robofast.notifier import sinks

    monkeypatch.setattr(sinks.smtplib, "SMTP", FakeSMTP)
    FakeSMTP.sent.clear()
    png = tmp_path / "weather-n1-aqawan1.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    cfg = tmp_path / "notifier.json"
    cfg.write_text(
        json.dumps(
            {
                "sinks": {
                    "mail": {
                        "type": "email",
                        "host": "127.0.0.1",
                        "tls": "none",
                        "sender": "robofast@example.org",
                        "to": ["owner@example.org"],
                    }
                }
            }
        )
    )
    outcome = await notify("body", "robofast n1: all good", cfg, "info", attachments=[png])
    assert outcome == {"mail": "sent"}
    [msg] = FakeSMTP.sent
    parts = list(msg.iter_attachments())
    assert [p.get_filename() for p in parts] == ["weather-n1-aqawan1.png"]
    assert parts[0].get_content_type() == "image/png"
    assert parts[0].get_content() == png.read_bytes()
    assert msg.get_body(("plain",)).get_content().strip() == "body"


# -- the telescope timeline of n20261215 (JDE 12-16) ------------------------------------------

#: n20261215's sequencer and supervisor logs (MST), cut to the lines the
#: timeline reads (tests/core/data/n20261215_timeline.log).
N1215_LOG = Path(__file__).parent / "data" / "n20261215_timeline.log"
N1215_WINDOW = (
    datetime(2026, 12, 15, 23, 30, tzinfo=UTC),
    datetime(2026, 12, 16, 15, 15, tzinfo=UTC),
)


def _n1215():
    from robofast import morning_plots

    inp = gather("n20261215", N1215_LOG.parent, logs=[N1215_LOG], night_rule=PHOENIX)
    t0, t1 = N1215_WINDOW
    return inp, morning_plots.telescope_states(inp.events, t1, t0)


def _at(spans, h, m, s=0, day=16):
    t = datetime(2026, 12, day, h, m, s, tzinfo=UTC)
    got = [st for a, b, st in spans if a <= t < b and st != "autofocus"]
    assert len(got) == 1, (t, got)
    return got[0]


def test_regression_20261215_hold_lines_are_events():
    pytest.importorskip("matplotlib")  # _n1215 renders the plots
    inp, _ = _n1215()
    holds = [e for e in inp.events if e["what"] == "operator_hold"]
    first = next(e for e in holds if e["detail"]["telescopes"] == ["t1", "t2"])
    assert first["t"] == datetime(2026, 12, 16, 0, 48, 37, 48000, tzinfo=UTC)
    assert first["detail"]["action"] == "pause"
    assert first["detail"]["reason"] == "T4 Moon-limb fiber hunt first (JDE 12-15)"
    carried = holds[0]
    assert carried["detail"] == {
        "action": "carried_over",
        "operator": None,
        "telescopes": ["t4"],
        "reason": "held before the service restarted",
    }


def test_regression_20261215_no_slewing_for_calibrations_or_after_the_close():
    """T1 showed "slewing" for the spectrograph's calibrations (23:30-00:05
    and from 13:25 to the plot's edge): a calibration target is not a slew."""
    pytest.importorskip("matplotlib")
    from robofast import morning_plots

    inp, states = _n1215()
    t1 = states["t1"]
    closed = datetime(2026, 12, 16, 13, 26, 49, tzinfo=UTC)  # aqawan1's morning close
    assert not [x for x in t1 if x[2] == "slewing" and x[1] > closed]
    assert _at(t1, 23, 45, day=15) == "calibration"  # the evening KiwiSpec biases/darks
    assert _at(t1, 0, 15) == "calibration"  # then T1's own biases/darks
    assert _at(t1, 13, 40) == "calibration"  # the morning KiwiSpec calibration
    # It had no end event: it stops at the log's last line, then unknown.
    last = [x for x in t1 if x[2] != "autofocus"][-1]
    assert last[2] == "unknown" and last[1] == N1215_WINDOW[1]
    assert last[0] < N1215_WINDOW[1] - timedelta(minutes=30)
    spec = morning_plots.spectrograph_states(inp.events, N1215_WINDOW[1])
    assert _at(spec, 23, 45, day=15) == "calibration"
    assert _at(spec, 13, 40) == "calibration"
    assert _at(spec, 3, 30) == "exposing"  # HIP96441, T1+T2


def test_regression_20261215_manual_session_is_manual():
    """T4 showed "slewing" 02:00-02:52 UTC: an operator's manual session."""
    pytest.importorskip("matplotlib")
    _, states = _n1215()
    t4 = states["t4"]
    for hm in ((2, 1), (2, 30), (2, 51)):
        assert _at(t4, *hm) == "manual"
    assert _at(t4, 1, 0) == "operator hold"  # carried over from the night before
    assert "slewing" not in {s for _, _, s in t4}
    assert _at(t4, 6, 0) == "waiting for lease"  # aqawan2 refused: T4 not parked


def test_regression_20261215_idle_gap_says_why():
    """T1 sat idle 00:29-02:52 UTC: plan done and closed, then the operator's
    pause (sent 00:29:06, taken in 00:48:37 when the sequencer woke), then
    a manual session cut by the shutter error, then the supervisor's 1800 s
    no-reopen lockout."""
    pytest.importorskip("matplotlib")
    _, states = _n1215()
    t1 = states["t1"]
    assert _at(t1, 0, 35) == "enclosure closed"
    for hm in ((0, 49), (1, 30), (2, 21)):
        assert _at(t1, *hm) == "operator hold"
    assert _at(t1, 2, 22) == "manual"
    for hm in ((2, 23), (2, 40), (2, 52)):
        assert _at(t1, *hm) == "shutter lockout"
    assert _at(t1, 2, 53) in ("slewing", "acquiring")
    # T2 was paused too, and in the lockout.
    assert _at(states["t2"], 1, 30) == "operator hold"
    assert _at(states["t2"], 2, 40) == "shutter lockout"


def test_regression_20261215_timeline_and_site_weather_figures(tmp_path):
    pytest.importorskip("matplotlib")
    from robofast import morning_plots

    inp, _ = _n1215()
    p = morning_plots.timeline_figure(inp.events, tmp_path / "t.png", window=N1215_WINDOW)
    assert p is not None and p.stat().st_size > 1000
    req = morning_plots.enclosure_requests(inp.events, "aqawan1", *N1215_WINDOW)
    assert [k for _, k in req["commands"]] == ["open", "close", "open", "close"]
    assert len(req["lease"]) == 2 and len(req["open"]) == 1
    req2 = morning_plots.enclosure_requests(inp.events, "aqawan2", *N1215_WINDOW)
    # aqawan2's sequencer waited for a lease from 02:52 until it gave up at 13:19.
    (a, b), *_ = req2["wanted"]
    assert a < datetime(2026, 12, 16, 2, 55, tzinfo=UTC) and b > datetime(
        2026, 12, 16, 13, 0, tzinfo=UTC
    )
