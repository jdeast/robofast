"""Telemetry between events (robofast/sequencer.py, "Telemetry between
events"; docs/telemetry.md): the sequencer reads each telescope's PWI
``Action("Status")`` every ``pwi_status_interval`` and publishes it to the
value registry. It publishes on its interval, survives failures and
timeouts (logged at most once a minute) and backs off after them, does
nothing with the interval 0, skips a round while the telescope's owner is
busy, and leaves an observing rig alone. It never changes the device's
state: a failed read keeps the owner's driver (no reconnect, now or at the
next observing command), and with no connected driver it does not
connect."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

from robofast.registry import Telemetry, ValueRegistry
from robofast.sequencer import PWI_BACKOFF_MAX, pwi_backoff
from robofast.testing.checks import wait_until
from robofast.testing.fakes import FakeDeviceError, FakePWI

INTERVAL = 0.1


class PWIReport(FakePWI):
    """The PWI server's ``Status`` report (robofast.devices.pwi_server,
    ``PWIMount.report``) over FakePWI's mount, with the fields the
    publisher reads; ``fail`` makes ``Status`` raise; ``alt`` overrides the
    mount's altitude."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0
        self.read_at: list[float] = []
        self.fail: str | None = None
        self.alt: float | None = 61.25

    def status(self) -> dict[str, Any]:
        out = super().status()
        out["pwi"].update(
            backend="pwi2", az_deg=181.5, focuser_position=4321.0, rotator_mech_deg=137.25
        )
        if self.alt is not None:
            out["pwi"]["alt_deg"] = self.alt
        out["rms_error_arcsec"] = {"alt": 0.42, "az": 0.81}
        out["ota"] = {
            "m1_temp": 4.5,
            "m2_temp": 4.25,
            "m3_temp": None,
            "ambient_temp": 3.75,
            "backplate_temp": 5.0,
            "fans_on": False,
        }
        return out

    def action(self, name: str, parameters: str = "") -> str:
        if name.lower() == "status":
            self.reads += 1
            self.read_at.append(time.monotonic())
            if self.fail:
                raise FakeDeviceError(self.fail)
        return super().action(name, parameters)


def with_report(rig, i: int = 0) -> PWIReport:
    report = PWIReport()
    rig.tels[i].pwi = report
    return report


async def connect(rig, i: int = 0) -> None:
    """The observing task's first command connects the owner's driver."""
    await rig.owners[f"t{i + 1}.telescope"].grant("observer").get("Connected")


async def run_publisher(seq):
    return asyncio.create_task(seq.publish_pwi_status(), name="pwi-telemetry")


async def stop(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def value(seq, name: str) -> Any:
    v = seq.registry.get(name)
    return None if v is None else v.value


async def test_publishes_on_its_interval(make_rig):
    rig = make_rig(seq={"pwi_status_interval": INTERVAL, "pwi_status_timeout": 0.3})
    report = with_report(rig)
    seq = rig.sequencer
    await connect(rig)
    task = await run_publisher(seq)
    try:
        await wait_until(lambda: report.reads >= 1, 2, what="the first read")
        assert value(seq, "t1.tel.alt") == 61.25
        report.alt = 62.0
        await wait_until(lambda: value(seq, "t1.tel.alt") == 62.0, 2, what="the next read")
        n = report.reads
        await asyncio.sleep(5 * INTERVAL)
        assert 3 <= report.reads - n <= 7  # on its interval, not faster
    finally:
        await stop(task)
    alt = seq.registry.get("t1.tel.alt")
    assert alt.unit == "deg" and alt.keyword == "ALT" and alt.max_age == 3 * INTERVAL
    assert value(seq, "t1.tel.az") == 181.5
    assert value(seq, "t1.tel.tracking") is report.model.tracking  # a bool, as PWI says
    assert seq.registry.get("t1.tel.tracking").keyword == "TRACKING"
    assert value(seq, "t1.mount.alt_rms_error_arcsec") == 0.42
    assert value(seq, "t1.mount.azm_rms_error_arcsec") == 0.81
    assert value(seq, "t1.focuser.position") == 4321.0
    # No focuser device in the frame pipeline: no FOCPOS in headers.
    assert seq.registry.get("t1.focuser.position").keyword is None
    # Never rotator.mechanical (the PA calibration's input).
    assert value(seq, "t1.rotator.pwi_mechanical") == 137.25
    assert seq.registry.get("t1.rotator.mechanical") is None
    assert value(seq, "t1.ota.m1_temp") == 4.5
    assert value(seq, "t1.ota.backplate_temp") == 5.0
    assert value(seq, "t1.ota.fans_on") is False
    assert seq.registry.get("t1.ota.m3_temp") is None  # not reported
    for name in ("t1.mount.alt_rms_error_arcsec", "t1.ota.m1_temp"):
        assert seq.registry.get(name).keyword is None  # status only
    # Reads only, on its own grant.
    sent = [e for e in rig.timeline.commands(outcome="sent") if "/telemetry/" in e.source]
    assert sent and all(e.source == "seq/telemetry/t1" for e in sent)
    assert {(e.what, e.detail["args"][:1]) for e in sent} <= {
        ("SupportedActions", ()),
        ("Action", ("Status",)),
    }


async def test_a_disconnected_mount_publishes_no_position(make_rig):
    """PWI not connected to the mount controller: its alt/az are not the
    mount's, so they are not published (the rest is)."""
    seq = make_rig().sequencer
    seq._publish_pwi_report(
        "t1",
        {
            "pwi": {"connected": False, "alt_deg": 0.0, "az_deg": 0.0, "tracking": False},
            "ota": {"m1_temp": 4.5},
        },
    )
    assert seq.registry.get("t1.tel.alt") is None and seq.registry.get("t1.tel.tracking") is None
    assert value(seq, "t1.ota.m1_temp") == 4.5


async def test_interval_zero_does_nothing(make_rig):
    rig = make_rig(seq={"pwi_status_interval": 0})
    report = with_report(rig)
    await asyncio.wait_for(rig.sequencer.publish_pwi_status(), 1)  # returns at once
    assert report.reads == 0 and not rig.timeline.commands()


async def test_not_a_pwi_server_is_not_read(make_rig):
    rig = make_rig(seq={"pwi_status_interval": INTERVAL})
    await connect(rig)
    task = await run_publisher(rig.sequencer)
    try:
        await asyncio.sleep(4 * INTERVAL)
    finally:
        await stop(task)
    sent = [e for e in rig.timeline.commands(outcome="sent") if e.source != "observer"]
    assert [e.what for e in sent] == ["SupportedActions"]  # asked once
    assert rig.sequencer.registry.get("t1.tel.alt") is None


async def test_survives_errors_and_logs_once_a_minute(make_rig, caplog):
    caplog.set_level(logging.WARNING, logger="robofast.sequencer")
    rig = make_rig(seq={"pwi_status_interval": INTERVAL, "pwi_status_timeout": 0.3})
    report = with_report(rig)
    report.fail = "PWI2 not answering"
    await connect(rig)
    task = await run_publisher(rig.sequencer)
    try:
        await wait_until(lambda: report.reads >= 4, 5, what="several failed reads")
        logged = [r for r in caplog.records if "PWI status for telemetry" in r.getMessage()]
        assert len(logged) == 1 and "PWI2 not answering" in logged[0].getMessage()
        assert not task.done()
        # Backing off: each wait twice the last (2, 4, 8 intervals).
        gaps = [b - a for a, b in zip(report.read_at, report.read_at[1:], strict=False)]
        for gap, want in zip(gaps, (2, 4, 8), strict=False):
            assert want * INTERVAL * 0.9 < gap < want * INTERVAL + 0.15, gaps
        report.fail = None
        await wait_until(
            lambda: rig.sequencer.registry.get("t1.tel.alt") is not None, 5, what="recovered"
        )
        # A read that works: back to the interval.
        n = report.reads
        await asyncio.sleep(4 * INTERVAL)
        assert report.reads - n >= 3
    finally:
        await stop(task)


async def test_a_timed_out_read_keeps_the_driver(make_rig, caplog):
    """A stalled PWI server (PWI2 around a focuser move): the telemetry
    read times out, but the owner keeps its driver, and the observing
    task's next command goes out on it, with no reconnect."""
    caplog.set_level(logging.WARNING, logger="robofast.sequencer")
    rig = make_rig(seq={"pwi_status_interval": INTERVAL, "pwi_status_timeout": 0.2})
    report = with_report(rig)
    seq = rig.sequencer
    owner = rig.owners["t1.telescope"]
    await connect(rig)
    generation = owner._generation
    task = await run_publisher(seq)
    try:
        await wait_until(lambda: value(seq, "t1.tel.alt") is not None, 2, what="first read")
        rig.tel.hang()
        await wait_until(
            lambda: any("PWI status for telemetry" in r.getMessage() for r in caplog.records),
            3,
            what="the timeout logged",
        )
        assert "DeviceTimeout" in caplog.text and not task.done()
        assert owner.connected and owner._generation == generation
        rig.tel.unhang()
        # The observing task's next command: the same driver, no reconnect.
        assert await owner.grant("observer").get("Altitude") is not None
        assert owner._generation == generation
        assert not rig.timeline.events("driver_discarded")
        assert not [
            e
            for e in rig.timeline.commands()
            if e.what == "Connected" and e.outcome == "sent" and e.source != "observer"
        ]
        report.alt = 10.0
        await wait_until(lambda: value(seq, "t1.tel.alt") == 10.0, 3, what="reads again")
    finally:
        rig.tel.unhang()
        await stop(task)
    assert owner._generation == generation and not rig.timeline.events("reconnected")


async def test_never_connects_a_disconnected_driver(make_rig):
    """No connected driver (nothing has connected the telescope yet): the
    publisher skips its rounds and sends nothing, not even Connected."""
    rig = make_rig(seq={"pwi_status_interval": INTERVAL})
    report = with_report(rig)
    owner = rig.owners["t1.telescope"]
    task = await run_publisher(rig.sequencer)
    try:
        await asyncio.sleep(4 * INTERVAL)
    finally:
        await stop(task)
    assert not owner.connected and report.reads == 0
    assert not rig.timeline.commands()  # nothing sent, nothing attempted


async def test_a_restarted_server_is_not_reconnected_by_telemetry(make_rig):
    """The device server restarted (Alpaca NotConnected): the observing
    task's commands would connect it again; a telemetry read only fails,
    and sends no Connected=True."""
    rig = make_rig(seq={"pwi_status_interval": INTERVAL, "pwi_status_timeout": 0.3})
    report = with_report(rig)
    owner = rig.owners["t1.telescope"]
    await connect(rig)
    grant = owner.grant("seq/telemetry/t1", passive=True)
    rig.tel.restart()  # Connected false; members raise NotConnected
    assert await rig.sequencer._pwi_publish_once("t1", grant, {}) == "failed"
    assert rig.tel.Connected is False and report.reads == 0
    assert not [
        e for e in rig.timeline.commands() if e.what == "Connected" and e.source != "observer"
    ]
    assert not rig.timeline.events("reconnected") and owner.connected


def test_backoff_schedule():
    """After a failure the wait doubles (from twice the interval) up to
    120 s; a read that works, or a skipped round, resets it."""
    d, waits = 15.0, []
    for _ in range(5):
        d = pwi_backoff(d, "failed", 15.0)
        waits.append(d)
    assert waits == [30.0, 60.0, 120.0, 120.0, 120.0] and PWI_BACKOFF_MAX == 120.0
    assert pwi_backoff(120.0, "ok", 15.0) == 15.0
    assert pwi_backoff(60.0, "skipped", 15.0) == 15.0
    assert pwi_backoff(15.0, "ok", 15.0) == 15.0
    # An interval above the cap is never shortened.
    assert pwi_backoff(200.0, "failed", 200.0) == 200.0


async def test_skips_a_busy_telescope(make_rig):
    """A command already queued or running on the telescope's owner goes
    first: the publisher skips that round rather than queue."""
    rig = make_rig(seq={"pwi_status_interval": INTERVAL}, command_timeout=2.0)
    report = with_report(rig)
    seq = rig.sequencer
    other = rig.owners["t1.telescope"].grant("observer")
    rig.tel.hang()
    held = asyncio.create_task(other.get("Altitude"))
    try:
        await wait_until(lambda: rig.owners["t1.telescope"].busy, 1, what="owner busy")
        grant = rig.owners["t1.telescope"].grant("seq/telemetry/t1", passive=True)
        assert await seq._pwi_publish_once("t1", grant, {}) == "skipped"
        assert report.reads == 0
        assert not [e for e in rig.timeline.commands(outcome="sent") if e.source != "observer"]
    finally:
        rig.tel.unhang()
        await held
    assert not rig.owners["t1.telescope"].busy
    assert await seq._pwi_publish_once("t1", grant, {}) == "ok" and report.reads == 1


async def test_does_not_disturb_an_observing_rig(make_rig):
    """Two telescopes observe short exposures with the publisher reading
    every 50 ms: frames as usual, no errors, values fresh."""
    rig = make_rig(
        telescopes=2,
        exptime=0.2,
        count=2,
        seq={"pwi_status_interval": 0.05, "pwi_status_timeout": 0.3},
    )
    reports = [with_report(rig, 0), with_report(rig, 1)]
    for r in reports:
        r.alt = None  # the mount's own, as it slews
    seq = rig.sequencer
    await rig.start()
    task = await run_publisher(seq)
    try:
        await wait_until(
            lambda: (
                sum(f["telescope"] == "t1" for f in seq.frames) >= 4
                and sum(f["telescope"] == "t2" for f in seq.frames) >= 4
            ),
            20,
            what="frames on both telescopes",
        )
    finally:
        await stop(task)
    assert all(r.reads >= 3 for r in reports)
    assert all(u.consecutive_errors == 0 and not u.gave_up for u in seq.units.values())
    assert not seq.timeline.events("observation_failed")
    assert not seq.timeline.events("telescope_error")
    assert value(seq, "t2.mount.azm_rms_error_arcsec") == 0.81
    assert value(seq, "t1.tel.alt") == reports[0].model.alt


async def test_pac_values_reach_the_registry():
    """The supervisor's ``pac`` (its fault channel's controller readings)
    becomes ``enclosure.*``, measured when the PAC was read."""

    class Sup:
        def status(self) -> dict[str, Any]:
            return {
                "shutter": "CLOSED",
                "safe": True,
                "pac": {
                    "temperatures": {"encl": 12.0, "panel_exhaust": 14.5},
                    "humidity": 35.0,
                    "doors": {"entry1": "CLOSED", "entry2": "OPEN", "panel": "CLOSED"},
                    "fault": False,
                    "error": True,
                    "op_mode": "AUTO",
                    "lights_on": False,
                    "age": 4.0,
                },
            }

    reg = ValueRegistry()
    await Telemetry(reg, supervisor=Sup(), enclosure_interval=10.0).poll_enclosure()
    got = {k: v.value for k, v in reg.snapshot(["enclosure"]).values.items()}
    assert got == {
        "enclosure.shutter": "CLOSED",
        "enclosure.safe": True,
        "enclosure.temp.encl": 12.0,
        "enclosure.temp.panel_exhaust": 14.5,
        "enclosure.humidity": 35.0,
        "enclosure.door.entry1": "CLOSED",
        "enclosure.door.entry2": "OPEN",
        "enclosure.door.panel": "CLOSED",
        "enclosure.fault": False,
        "enclosure.error": True,
        "enclosure.op_mode": "AUTO",
        "enclosure.lights_on": False,
    }
    temp = reg.get("enclosure.temp.encl")
    assert temp.unit == "C" and temp.keyword is None and temp.max_age == 30.0
    shutter = reg.get("enclosure.shutter")
    assert 3.5 < (shutter.measured - temp.measured).total_seconds() < 4.5
