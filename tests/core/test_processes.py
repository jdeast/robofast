"""The supervisor and the sequencer in separate processes (fast tier, fakes).

The fake devices live in this test process behind a FakeAlpacaServer, so
they outlive whichever process a test kills; ground truth comes straight
from the fakes. The dome has a hardware heartbeat (``HB_TIMEOUT``).
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest

from robofast import DeviceOwner, Observation, Sequencer, SequencerConfig, Timeline
from robofast.lease_client import RemoteSupervisor
from robofast.testing.alpaca_server import FakeAlpacaServer
from robofast.testing.checks import wait_until
from robofast.testing.fakes import (
    FakeCamera,
    FakeDome,
    FakeObservingConditions,
    FakeSafetyMonitor,
    FakeTelescope,
    FakeWeather,
)
from robofast.testing.processes import SequencerProcess, Service, SupervisorProcess

from .conftest import FAST_REMOTE, FAST_SAFETY, FAST_SEQ

HB_TIMEOUT = 1.0  # the dome's own heartbeat timeout
TRAVEL = 0.2  # shutter travel
SAFETY = {
    **FAST_SAFETY,
    "heartbeat_interval": 0.1,
    "heartbeat_timeout": HB_TIMEOUT,
    "heartbeat_max_loop_age": 0.5,
}
MARGIN = 1.0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Site:
    """Fake devices served over Alpaca, plus the processes a test started."""

    workdir: Path
    weather: FakeWeather = field(default_factory=FakeWeather)
    dome: FakeDome = field(default_factory=lambda: FakeDome(TRAVEL, HB_TIMEOUT))
    tel: FakeTelescope = field(default_factory=FakeTelescope)
    cam: FakeCamera = field(default_factory=FakeCamera)
    services: list[Service] = field(default_factory=list)
    tasks: list[asyncio.Task] = field(default_factory=list)
    remotes: list[RemoteSupervisor] = field(default_factory=list)

    def __post_init__(self) -> None:
        devices = {
            "dome": self.dome,
            "telescope": self.tel,
            "camera": self.cam,
            "safetymonitor": FakeSafetyMonitor(self.weather),
            "observingconditions": FakeObservingConditions(self.weather),
        }
        self.server = FakeAlpacaServer(devices).start()

    def supervisor(
        self, port: int = 0, tag: str = "supervisor", **safety: float
    ) -> SupervisorProcess:
        a = self.server.address
        config = {
            "listen": f"127.0.0.1:{port}",
            "devices": {"dome": a, "safetymonitor": a, "observingconditions": a},
            "telescopes": {"t1": {"telescope": a, "camera": a}},
            "safety": {**SAFETY, **safety},
            # In this run's directory, not the user's data directory; shared
            # by a restarted supervisor (its safe-since file sits beside it).
            "mode_file": str(self.workdir / "mode.json"),
        }
        proc = SupervisorProcess(config, self.workdir, tag)
        self.services.append(proc)
        return proc

    def sequencer_process(self, url: str, tag: str = "sequencer", **config) -> Service:
        """The production sequencer entry point, on one telescope."""
        a = self.server.address
        config = {
            "name": "enclosure",
            "sequencer_name": "seq",
            "supervisor_url": url,
            "telescopes": {"t1": {"telescope": a, "camera": a}},
            "sequencer": FAST_SEQ,
            "lease_client": FAST_REMOTE,
            "plan": {
                "type": "static",
                "targets": [{"name": "target", "exptime": 30, "count": 1000}],
            },
            **config,
        }
        proc = SequencerProcess(config, self.workdir, tag)
        self.services.append(proc)
        return proc

    def sequencer(self, url: str) -> Sequencer:
        """A sequencer in this process (fakes driven directly), leasing over HTTP."""
        tl = Timeline()
        remote = RemoteSupervisor(url, **FAST_REMOTE)
        self.remotes.append(remote)
        seq = Sequencer(
            "seq",
            supervisor=remote,
            telescope=DeviceOwner("telescope", lambda: self.tel, tl, default_timeout=0.5),
            camera=DeviceOwner("camera", lambda: self.cam, tl, default_timeout=0.5),
            plan=lambda: Observation("target", exptime=30.0, count=1000),
            timeline=tl,
            config=SequencerConfig(**FAST_SEQ),
        )
        self.tasks.append(asyncio.create_task(seq.run(), name="seq"))
        return seq

    async def close(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for r in self.remotes:
            await r.aclose()
        for s in self.services:
            s.stop()
        self.server.stop()

    # ground truth
    def closed(self) -> bool:
        return self.dome.state() == 1

    def observing(self) -> bool:
        return self.dome.state() == 0 and self.cam.CameraState == 2

    def safe_state(self) -> bool:
        return self.closed() and self.tel.AtPark and self.cam.CameraState == 0


@pytest.fixture
async def site(tmp_path):
    s = Site(tmp_path)
    yield s
    await s.close()


def _get(url: str, path: str, method: str = "GET") -> httpx.Response:
    return httpx.request(method, url + path, trust_env=False, timeout=5)


async def test_sequencer_process_killed_lease_expires(site):
    sup = site.supervisor()
    seq = site.sequencer_process(sup.url)
    await wait_until(site.observing, 20, what="open and exposing")
    seq.signal(signal.SIGKILL)
    ttl = SAFETY["lease_ttl"]
    dt = await wait_until(site.closed, ttl + MARGIN, what="closed after the lease expired")
    lease = _get(sup.url, "/status").json()["lease"]
    assert lease["revoked"] and "not renewed" in lease["reason"]
    assert dt >= ttl - FAST_SEQ["lease_renew_interval"]
    assert site.dome.watchdog_trips == 0  # the supervisor closed it, not the hardware
    # Nobody is left to park or abort: the cost of a sequencer crash.
    assert not site.tel.AtPark
    print(f"sequencer SIGKILL: closed {dt:.2f} s later (lease_ttl {ttl} s)")


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGSTOP], ids=["killed", "hung"])
async def test_supervisor_dies_heartbeat_closes(site, sig):
    sup = site.supervisor()
    seq = site.sequencer(sup.url)
    await wait_until(site.observing, 10, what="open and exposing")
    t0 = time.monotonic()
    os.kill(sup.pid, sig)
    closed = await wait_until(site.closed, HB_TIMEOUT + TRAVEL + MARGIN, what="hardware close")
    await wait_until(site.safe_state, 5, what="closed, parked, camera idle")
    safe = time.monotonic() - t0
    assert site.dome.watchdog_trips == 1
    noticed = seq.timeline.first_event("cancel_requested").t - t0
    reason = seq.timeline.first_event("cancel_requested").detail["reason"]
    assert "unreachable" in reason, reason
    await wait_until(lambda: seq.cleanups, 5)
    report = seq.cleanups[0]
    assert report.aborted and report.parked and not report.errors, report
    assert noticed < FAST_REMOTE["poll"] + FAST_REMOTE["timeout"] + 0.5
    assert closed < HB_TIMEOUT + TRAVEL + 0.5
    print(
        f"supervisor {signal.Signals(sig).name}: sequencer noticed {noticed:.2f} s,"
        f" hardware closed {closed:.2f} s, safe state {safe:.2f} s"
        f" (heartbeat timeout {HB_TIMEOUT} s)"
    )


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
async def test_supervisor_restart(site, warm):
    """A restarted supervisor starts closed, rejects the old leases, and the
    sequencer gets a new one only after the reopen hold -- unless the weather
    was safe up to just before the restart (``warm``: its safe-since file
    restored, safety.safe_since_restore_gap), when it reopens at once
    (onsky 2026-12-10: each hot redeploy cost a 30-min hold)."""
    port = _free_port()
    hold = 3.0  # long enough that reopening before it is not a race
    first = site.supervisor(port, "first", reopen_hold=hold, safe_since_restore_gap=120.0)
    seq = site.sequencer(first.url)
    await wait_until(site.observing, hold + 10, what="open and exposing")
    token = _get(first.url, "/status").json()["lease"]["token"]
    first.signal(signal.SIGKILL)
    await wait_until(site.safe_state, HB_TIMEOUT + 3, what="closed, parked, camera idle")

    safe_file = site.workdir / "mode.safe.json"
    assert safe_file.exists()
    if not warm:
        safe_file.unlink()  # a cold start: nothing known about the weather
    second = site.supervisor(port, "second", reopen_hold=hold, safe_since_restore_gap=120.0)
    t_ready = time.monotonic()
    assert second.url == first.url and second.epoch != first.epoch
    assert _get(second.url, f"/leases/{token}").status_code == 404
    assert _get(second.url, f"/leases/{token}/renew", "POST").status_code == 404
    assert site.closed()
    opened = await wait_until(lambda: site.dome.state() == 0, hold + 5, what="reopen")
    starts = seq.timeline.events("observe_start")
    # Exactly one generation starts on the restarted supervisor, after the
    # hold. Before the kill the sequencer may have started more than one: a
    # lease poll timing out on a loaded machine (FAST_REMOTE's 0.5 s) cancels
    # a generation and the next lease starts another (fast tier, 2026-12-05).
    gens = [e.detail["gen"] for e in starts]
    assert gens == sorted(gens) and gens[0] == 1
    after = [e for e in starts if e.t >= t_ready]
    assert len(after) == 1 and len(starts) >= 2
    if warm:
        assert after[0].t - t_ready < hold and opened < hold
    else:
        assert after[0].t - t_ready >= hold
        assert opened >= hold
    print(
        f"supervisor restart: up in {second.startup:.2f} s; reopened {opened:.2f} s"
        f" after it was ready (reopen_hold {hold} s)"
    )


async def test_lease_request_is_idempotent(make_rig):
    """Repeating a lease request (e.g. after a lost answer) returns the same
    lease instead of stranding it."""
    from robofast.supervisor_service import SupervisorServer

    rig = make_rig(safety=dict(reopen_hold=0.1))
    await rig.start(sequencer=False)
    server = await SupervisorServer(rig.supervisor).start()
    body = {"holder": "x", "wait": 3, "request": "r1"}
    try:
        async with httpx.AsyncClient(base_url=server.url, trust_env=False) as http:
            a = (await http.post("/leases", json=body, timeout=5)).json()
            b = (await http.post("/leases", json=body, timeout=5)).json()
            assert a["granted"] and a["lease"]["token"] == b["lease"]["token"]
            c = await http.post("/leases", json={**body, "request": "r2", "wait": 0.3}, timeout=5)
            assert c.json() == {"granted": False}  # the first is still outstanding
    finally:
        await server.stop()


async def test_supervisor_sigterm_closes_before_exiting(site):
    sup = site.supervisor()
    seq = site.sequencer(sup.url)
    await wait_until(site.observing, 10, what="open and exposing")
    sup.signal(signal.SIGTERM)
    await asyncio.to_thread(sup.proc.wait, 10)
    assert site.dome.state() in (1, 3)  # closed or closing, commanded by the supervisor
    await wait_until(site.safe_state, 5, what="closed, parked, camera idle")
    assert site.dome.watchdog_trips == 0
    assert "supervisor stopping" in seq.timeline.first_event("cancel_requested").detail["reason"]


# -- recovery from a sequencer crash --------------------------------------------


def _post(url: str, path: str, **body: object) -> httpx.Response:
    return httpx.post(url + path, json=body, trust_env=False, timeout=5)


def _lease(url: str) -> dict:
    return _get(url, "/status").json()["lease"]


def _alarms(url: str) -> list[str]:
    return _get(url, "/status").json()["alarms"]


async def _kill_while_exposing(site: Site, url: str) -> tuple[dict, float]:
    """Start a sequencer process and SIGKILL it mid-exposure; return its lease."""
    seq = site.sequencer_process(url, "first")
    await wait_until(site.observing, 20, what="open and exposing")
    lease = _lease(url)
    seq.signal(signal.SIGKILL)
    return lease, time.monotonic()


async def test_restarted_sequencer_recovers(site):
    """SIGKILL mid-exposure, restarted at once (as systemd would): the new
    process waits for the old lease to lapse, aborts and parks, recovers the
    lease once the enclosure is closed, and observes again under a new one."""
    sup = site.supervisor()
    old, t0 = await _kill_while_exposing(site, sup.url)
    second = site.sequencer_process(sup.url, "second")
    await wait_until(site.closed, SAFETY["lease_ttl"] + MARGIN, what="closed")
    closed = time.monotonic() - t0
    # Parked-and-idle lasts only until the new lease, so use the report (and
    # the supervisor, which grants nothing until it has read AtPark).
    await wait_until(lambda: second.log_line("startup_cleanup_done"), 5, what="cleanup")
    safe = time.monotonic() - t0
    assert "'aborted': ['t1'], 'parked': ['t1'], 'errors': []" in second.log_line(
        "startup_cleanup_done"
    )
    assert site.cam.exposures_aborted == 1
    await wait_until(lambda: _lease(sup.url)["id"] != old["id"], 10, what="a new lease")
    recovered = time.monotonic() - t0
    await wait_until(site.observing, 10, what="observing again")
    observing = time.monotonic() - t0
    new = _lease(sup.url)
    assert new["id"] == old["id"] + 1 and new["holder"] == old["holder"] == "seq"
    assert new["live"] and site.cam.exposures_started == 2
    assert "lease_recovered" in sup.log_path.read_text()
    print(
        f"sequencer SIGKILL + restart: closed {closed:.2f} s, cleaned up {safe:.2f} s,"
        f" new lease {recovered:.2f} s, observing again {observing:.2f} s"
        f" (lease_ttl {SAFETY['lease_ttl']} s, reopen_hold {SAFETY['reopen_hold']} s)"
    )


async def test_sequencer_sigterm_cleans_up_and_releases(site):
    """``systemctl stop``: no orphan to recover."""
    sup = site.supervisor()
    seq = site.sequencer_process(sup.url)
    await wait_until(site.observing, 20, what="open and exposing")
    seq.signal(signal.SIGTERM)
    assert await asyncio.to_thread(seq.proc.wait, 10) == 0
    assert _lease(sup.url)["released"]
    await wait_until(site.safe_state, 2, what="closed, parked, camera idle")


async def test_recover_refused_while_live_or_for_another_holder(site):
    sup = site.supervisor()
    seq = site.sequencer_process(sup.url)
    await wait_until(site.observing, 20, what="open and exposing")
    path = f"/leases/{_lease(sup.url)['token']}/recover"
    live = _post(sup.url, path, holder="seq")
    assert live.status_code == 409 and "live" in live.json()["error"]
    seq.signal(signal.SIGKILL)
    await wait_until(site.closed, SAFETY["lease_ttl"] + MARGIN, what="closed")
    other = _post(sup.url, path, holder="other")
    assert other.status_code == 409 and "belongs to 'seq'" in other.json()["error"]
    assert _post(sup.url, path, holder="seq").json()["released_now"] is True
    assert _post(sup.url, path, holder="seq").json()["released_now"] is False  # idempotent


async def test_twin_sequencers_race_to_recover(site):
    """Two restarted processes with the same holder (a deployment error):
    one recovery, one lease at a time, and observing resumes. (A twin's
    startup cleanup may still abort the other's first exposure.)"""
    sup = site.supervisor()
    old, _ = await _kill_while_exposing(site, sup.url)
    twins = [site.sequencer_process(sup.url, f"twin{i}") for i in (1, 2)]
    await wait_until(lambda: _lease(sup.url)["id"] != old["id"], 15, what="a new lease")
    await wait_until(site.observing, 10, what="observing again")
    assert sup.log_path.read_text().count("lease_recovered") == 1
    # > old + 1 when one twin's startup cleanup cut the other's first generation short
    assert _lease(sup.url)["id"] >= old["id"] + 1
    assert all(t.proc.poll() is None for t in twins)


async def test_orphan_alarm_and_operator_clear(site):
    """Not restarted: the supervisor alarms after orphan_timeout and stays
    closed; an operator clears the lease, and still nothing is granted until
    the telescope is parked."""
    orphan_timeout = 1.0
    sup = site.supervisor(orphan_timeout=orphan_timeout)
    old, t0 = await _kill_while_exposing(site, sup.url)
    await wait_until(
        lambda: any("orphaned" in a for a in _alarms(sup.url)),
        SAFETY["lease_ttl"] + orphan_timeout + MARGIN,
        what="orphan alarm",
    )
    alarmed = time.monotonic() - t0
    assert site.closed() and not site.tel.AtPark
    path = f"/leases/{old['token']}/clear"
    assert _post(sup.url, path, operator=" ", reason="x").status_code == 400
    r = _post(sup.url, path, operator="jde", reason="sequencer host down")
    assert r.status_code == 200 and r.json()["released_now"] is True
    assert "cleared by jde: sequencer host down" in sup.log_path.read_text()
    assert _get(sup.url, "/status").json()["orphaned_for"] is None
    refused = _post(sup.url, "/leases", holder="x", wait=0.5).json()
    assert refused == {"granted": False}  # the telescope is still unparked
    assert any("telescope not parked" in a for a in _alarms(sup.url))
    site.tel.Park()
    granted = _post(sup.url, "/leases", holder="x", wait=2).json()
    assert granted["granted"] and granted["lease"]["id"] == old["id"] + 1
    print(
        f"orphan alarm {alarmed:.2f} s after SIGKILL"
        f" (lease_ttl {SAFETY['lease_ttl']} s, orphan_timeout {orphan_timeout} s)"
    )


# -- the sequencer service's exits ------------------------------------------------


async def test_sequencer_service_calibration_plan_finishes(site):
    """A calibration-only plan: biases and darks with the enclosure closed
    (no lease is ever requested), the telescope never unparked; then the
    process exits 0."""
    sup = site.supervisor()
    plan = {"type": "calibration", "biases": 2, "darks": [[0.2, 2]]}
    seq = site.sequencer_process(sup.url, plan=plan)
    assert await asyncio.to_thread(seq.proc.wait, 20) == 0
    assert site.cam.exposures_started == 4
    assert site.tel.AtPark and not site.tel.Tracking
    assert seq.log_line("closed_start") and seq.log_line("plan_exhausted")
    assert _lease(sup.url) is None  # never asked for
    assert site.closed() and site.dome.opens == 0


async def test_sequencer_service_sits_out_and_needs_operator(site):
    """Its only telescope sits out until let back in (the same error three
    times): the enclosure closes but the service keeps running, re-checking
    until dawn; stopped while it still sits out, it exits 3, which systemd
    does not restart."""
    site.cam.fail("camera gone")
    sup = site.supervisor()
    seq = site.sequencer_process(sup.url)
    await wait_until(lambda: seq.log_line("sitting_out"), 20, what="sitting out")
    await wait_until(site.closed, 10, what="closed")
    assert site.tel.AtPark
    assert seq.proc.poll() is None  # still running, waiting to be let back in
    assert not seq.log_line("night_over")
    seq.signal(signal.SIGTERM)
    assert await asyncio.to_thread(seq.proc.wait, 20) == 3
    assert seq.log_line("needs an operator")


def test_sequencer_service_bad_config_exits_2(tmp_path):
    bad = tmp_path / "enclosure.json"
    bad.write_text(json.dumps({"name": "x", "telescopes": {}, "plan": {"type": "static"}}))
    proc = Service("robofast.sequencer_service", "--config", str(bad), log_path=tmp_path / "log")
    assert proc.proc.wait(20) == 2
    proc.stop()
    assert "no telescopes" in proc.log_path.read_text()
