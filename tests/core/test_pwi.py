"""The PWI server, client, simulators and jog tool (docs/pwi.md).

Fast tier: the simulators and the server run in this process (on their own
threads). Nothing here leaves loopback; the "tunnel" tests show that a
loopback endpoint that is not a registered simulator is refused without the
hardware gate.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import socket
import tempfile
import time
from pathlib import Path

import pytest

from robofast import hwgate
from robofast.alpaca_client import (
    ActionNotImplementedException,
    AlpacaDevice,
    InvalidOperationException,
    InvalidValueException,
    NotConnectedException,
    NotImplementedException,
    ParkedException,
)
from robofast.devices.pwi_client import (
    PWI2Client,
    PWI4Client,
    PWICommandError,
    PWIError,
    PWIProtocolError,
    PWITimeout,
    make_client,
    parse_pwi2_status,
    parse_pwi4_status,
)
from robofast.devices.pwi_homed import HomeRecord, encoders_reset
from robofast.devices.pwi_jog import Jog, JogRefused, plan_altaz, plan_radec
from robofast.devices.pwi_jog import main as jog_main
from robofast.devices.pwi_server import PWIConfig, PWIServer, target_altaz
from robofast.devices.pwi_sim import SIM_LATITUDE, SIM_LONGITUDE, PWISim, pwi2_status
from robofast.testing.checks import wait_until
from robofast.testing.tunnel import FakeTunnel

ROOT = Path(__file__).resolve().parents[2]
BACKENDS = ("pwi4", "pwi2")
T = 5.0


def config(port: int, backend: str, **kw) -> PWIConfig:
    base = {
        "name": "test",
        "backend": backend,
        "latitude": SIM_LATITUDE,
        "longitude": SIM_LONGITUDE,
        "elevation": 2000.0,
        "min_alt": 20.0,
        "max_alt": 85.0,
        "park_alt": 30.0,
        "park_az": 90.0,
        "focus_min": 100,
        "focus_max": 33000,
        "ports": {"imager": 1, "fau": 2},
        "listen": "127.0.0.1:0",
        "pwi": {"host": "127.0.0.1", "port": port, "timeout": 2.0},
        "status_max_age": 0.05,
        "slew_report_min": 0.2,
        "watch_interval": 0.1,
        "m3_timeout": 5.0,
        "request_timeout": 5.0,
        "allow_find_home": True,
        # Never the real data directory's record.
        "home_record": str(Path(tempfile.mkdtemp(prefix="pwi-home-")) / "home.json"),
    }
    return PWIConfig.from_dict({**base, **kw})


@pytest.fixture
def make():
    made: list = []

    def build(
        backend: str,
        *,
        ready: bool = True,
        hardware: bool = False,
        allow_unhomed: bool = False,
        sim_kw=None,
        **kw,
    ):
        skw = {
            "slew_rate": 20.0,
            "home_time": 0.3,
            "m3_time": 0.3,
            "ready": ready,
            "homed": True,
            "report_homed": True,
            **(sim_kw or {}),
        }
        sim = PWISim(backend, **skw)
        sim.start()
        made.append(sim)
        server = PWIServer(
            config(sim.port, backend, **kw), hardware=hardware, allow_unhomed=allow_unhomed
        ).start()
        made.append(server)
        return sim, server

    yield build
    for x in reversed(made):
        x.stop()


async def device(server: PWIServer, kind: str = "telescope") -> AlpacaDevice:
    d = AlpacaDevice(server.address, kind)
    await d.connect(timeout=T)
    return d


async def until(fn, timeout: float = 5.0, what: str = "") -> None:
    t0 = time.monotonic()
    while not await fn():
        if time.monotonic() - t0 > timeout:
            raise AssertionError(f"timed out: {what}")
        await asyncio.sleep(0.05)


# -- the gate -------------------------------------------------------------------------------


@pytest.mark.parametrize("backend", BACKENDS)
def test_tunnel_on_loopback_is_refused_without_the_gate(backend):
    tunnel = FakeTunnel()
    try:
        for allow, hw in ((False, False), (True, False), (False, True)):
            cfg = config(tunnel.port, backend, allow_hardware=allow)
            with pytest.raises(hwgate.HardwareNotAllowed, match="not a simulator"):
                PWIServer(cfg, hardware=hw)
        time.sleep(0.2)
        assert not tunnel.touched  # not even a connection
        # The gate open (config AND --hardware): allowed, still nothing sent
        # until a client asks.
        server = PWIServer(config(tunnel.port, backend, allow_hardware=True), hardware=True)
        server.stop()
        assert not tunnel.touched
    finally:
        tunnel.close()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_tunnel_taking_the_port_later_is_never_sent_anything(make, backend):
    """The simulator goes away and something else (a tunnel) listens on its
    port: the server refuses before sending a byte."""
    sim, server = make(backend)
    tel = await device(server)
    await tel.get("Altitude", timeout=T)
    port = sim.port
    sim.stop()
    tunnel = socket.socket()
    tunnel.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    tunnel.bind(("127.0.0.1", port))
    tunnel.listen()
    tunnel.settimeout(0.5)
    try:
        await asyncio.sleep(0.2)  # past the status cache
        with pytest.raises(Exception, match="not a simulator"):
            await tel.get("Altitude", timeout=T)
        with pytest.raises(TimeoutError):
            tunnel.accept()  # never connected to
    finally:
        tunnel.close()
        await tel.aclose()


def test_not_loopback_is_refused_without_the_gate():
    cfg = config(8220, "pwi4", pwi={"host": "192.0.2.1", "port": 8220})
    with pytest.raises(hwgate.HardwareNotAllowed, match="not loopback"):
        PWIServer(cfg)


@pytest.mark.parametrize("name", ["t1_pwi2", "t2_pwi2", "t1_pwi4", "t2_pwi4"])
def test_remote_configs_need_hardware_flag(name):
    path = ROOT / "sites" / "minerva" / "remote" / f"{name}.json"
    d = json.loads(path.read_text())
    cfg = PWIConfig.from_dict(d)
    assert cfg.allow_hardware and cfg.pwi.host == "127.0.0.1"
    assert cfg.min_alt == 21.0 and cfg.max_alt == 83.0 and cfg.max_jog_deg <= 10.0
    with FakeTunnel() as tunnel:  # the tunnel, on a free port
        d["pwi"]["port"] = tunnel.port
        with pytest.raises(hwgate.HardwareNotAllowed):
            PWIServer(PWIConfig.from_dict(d))  # no --hardware
        assert not tunnel.touched


def test_jog_refuses_tunnel_without_hardware(tmp_path, capsys):
    tunnel = FakeTunnel()
    try:
        cfg = json.loads((ROOT / "sites/minerva/remote/t1_pwi2.json").read_text())
        cfg["pwi"]["port"] = tunnel.port
        p = tmp_path / "c.json"
        p.write_text(json.dumps(cfg))
        with pytest.raises(SystemExit) as e:
            jog_main(["--config", str(p), "--log", str(tmp_path / "j.log"), "stop"])
        assert e.value.code == 2
        assert not tunnel.touched
        assert "not a simulator" in (tmp_path / "j.log").read_text()
    finally:
        tunnel.close()


# -- the client ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", BACKENDS)
async def test_client_status_and_allowlist(backend):
    sim = PWISim(backend).start()
    c = make_client(backend, "127.0.0.1", sim.port, timeout=1.0)
    try:
        st = await c.status()
        assert not st.connected and not st.motors_enabled and st.m3_port == 1
        assert st.lst_hours is not None and abs(st.alt_deg - 30.0) < 1e-6
        assert sim.model.commands == []  # a status read commands nothing
        with pytest.raises(PWIError, match="not an allowed"):
            if backend == "pwi4":
                await c._cmd("/mount/sync")  # type: ignore[attr-defined]
            else:
                await c._cmd("mount", "sync")  # type: ignore[attr-defined]
        sim.set_mode("garble")
        with pytest.raises(PWIProtocolError):
            await c.status()
        sim.set_mode("http500")
        with pytest.raises(PWICommandError):
            await c.status()
        sim.set_mode("hang")
        t0 = time.monotonic()
        with pytest.raises(PWITimeout):
            await c.status()
        assert time.monotonic() - t0 < 3.0
    finally:
        await c.aclose()
        sim.stop()


def test_pwi2_moving_quirk_and_parsing():
    from robofast.devices.pwi_sim import CDK700Model

    m = CDK700Model(ready=True)
    st = parse_pwi2_status(pwi2_status(m))
    assert st.raw["mount.moving"] == "True"  # not tracking: PWI2 says moving
    assert st.slewing is None  # ... which means nothing
    m.set_tracking(True)
    st = parse_pwi2_status(pwi2_status(m))
    assert st.tracking and st.slewing is False
    with pytest.raises(PWIProtocolError):
        parse_pwi2_status("<html/>")
    with pytest.raises(PWIProtocolError):
        parse_pwi4_status("mount.is_connected=true\n")


# -- the server -------------------------------------------------------------------------------


@pytest.mark.parametrize("backend", BACKENDS)
async def test_connecting_and_reading_never_commands(make, backend):
    sim, server = make(backend, ready=False)
    tel = await device(server)
    foc = await device(server, "focuser")
    rot = await device(server, "rotator")
    for member in ("Altitude", "Azimuth", "RightAscension", "Slewing", "Tracking", "AtPark"):
        await tel.get(member, timeout=T)
    await foc.get("Position", timeout=T)
    await rot.get("Position", timeout=T)
    json.loads(await tel.call("Action", "Status", "", timeout=T))
    await asyncio.sleep(0.3)  # the limit watch reads too
    assert sim.model.commands == []
    assert not sim.model.connected and sim.model.enabled == [False, False]
    # Motion is refused until connected and enabled -- explicitly.
    with pytest.raises(InvalidOperationException, match="MountConnect"):
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await tel.call("Action", "MountConnect", "", timeout=T)
    with pytest.raises(InvalidOperationException, match="MotorsEnable"):
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await tel.call("Action", "MotorsEnable", "", timeout=T)
    await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await until(lambda: _not(tel.get("Slewing", timeout=T)), what="slew end")
    assert abs(await tel.get("Altitude", timeout=T) - 40.0) < 0.01
    for c in (tel, foc, rot):
        await c.aclose()


async def _not(aw):
    return not await aw


@pytest.mark.parametrize("backend", BACKENDS)
async def test_altitude_limits_are_enforced(make, backend):
    sim, server = make(backend)
    tel = await device(server)
    for alt in (19.9, 85.1):
        with pytest.raises(InvalidValueException, match="outside"):
            await tel.put("SlewToAltAzAsync", Altitude=alt, Azimuth=100.0, timeout=T)
    await tel.set("Tracking", True, timeout=T)
    lst = await tel.get("SiderealTime", timeout=T)
    # Below the horizon limit: hour angle 6 h at Dec -40.
    with pytest.raises(InvalidValueException, match="outside"):
        await tel.call("SlewToCoordinatesAsync", (lst - 6.0) % 24, -40.0, timeout=T)
    # Near the zenith: above max_alt.
    with pytest.raises(InvalidValueException, match="outside"):
        await tel.call("SlewToCoordinatesAsync", lst, SIM_LATITUDE, timeout=T)
    assert not any("goto" in c or "move" in c for c in sim.model.commands)
    ra, dec = (lst - 1.0) % 24, 20.0
    alt, _ = target_altaz(ra, dec, lst, SIM_LATITUDE)
    assert 20 < alt < 85
    await tel.call("SlewToCoordinatesAsync", ra, dec, timeout=T)
    assert await tel.get("Slewing", timeout=T)
    await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=30, what="slew end")
    assert abs(await tel.get("Declination", timeout=T) - dec) < 0.5
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_abort_park_home(make, backend):
    sim, server = make(backend, sim_kw={"slew_rate": 2.0})
    tel = await device(server)
    await tel.put("SlewToAltAzAsync", Altitude=60.0, Azimuth=120.0, timeout=T)
    await asyncio.sleep(0.3)
    await tel.call("AbortSlew", timeout=T)
    alt = sim.model.state()["alt"]
    await asyncio.sleep(0.3)
    assert abs(sim.model.state()["alt"] - alt) < 1e-6  # stopped
    assert alt < 59.0
    sim.model.slew_rate = 20.0
    await tel.call("Park", timeout=T)
    await until(lambda: tel.get("AtPark", timeout=T), what="parked")
    assert not await tel.get("Tracking", timeout=T)
    with pytest.raises(ParkedException):
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await tel.call("Unpark", timeout=T)
    await tel.put("FindHome", timeout=T)
    await until(lambda: tel.get("AtHome", timeout=T), what="home")
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_stop_action_needs_no_connection(make, backend):
    sim, server = make(backend, sim_kw={"slew_rate": 1.0})
    sim.model.goto_altaz(60.0, 120.0)
    tel = AlpacaDevice(server.address, "telescope")
    with pytest.raises(NotConnectedException):
        await tel.get("Altitude", timeout=T)
    await tel.call("Action", "Stop", "", timeout=T)
    assert not sim.model.state()["slewing"]
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    ("rate", "start", "low", "high"), [(5.0, 24.0, 19.0, 21.5), (15.0, 50.0, 26.0, 28.6)]
)
async def test_limit_watch_stops_a_mount_going_low(make, backend, rate, start, low, high):
    """A stop coasts (stop_distance 8 deg from 15 deg/s): the watch stops a
    mount heading for the limit early enough that it would come to rest
    inside it. (The simulator stops dead, so it ends where the stop was sent.)"""
    sim, server = make(backend, sim_kw={"slew_rate": rate, "alt": start})
    # Something else (not robofast) slews it toward the horizon.
    with sim.model.lock:
        sim.model.goto_altaz(5.0, 90.0)
    await until(lambda: _async(server.mount.watch_stops >= 1), timeout=8, what="watch stop")
    # The count goes up just before the stop is sent.
    await until(lambda: _async(not sim.model.state()["slewing"]), timeout=3, what="stopped")
    st = sim.model.state()
    assert not st["slewing"] and low < st["alt"] < high


@pytest.mark.parametrize("backend", BACKENDS)
async def test_limit_watch_leaves_a_fast_slew_to_a_target_inside_the_limits(make, backend):
    sim, server = make(backend, sim_kw={"slew_rate": 15.0, "alt": 70.0})
    tel = await device(server)
    await tel.put("SlewToAltAzAsync", Altitude=21.0, Azimuth=90.0, timeout=T)
    await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=10, what="slew end")
    assert abs(sim.model.state()["alt"] - 21.0) < 0.01
    assert server.mount.watch_stops == 0
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_limit_watch_skips_a_bad_read(make, backend):
    """MINERVA T1, 2026-11-05: PWI2 reported 61.4 deg altitude mid-slew from
    near 40. One read implying a speed no mount reaches is not motion: no stop."""
    _sim, server = make(backend, sim_kw={"alt": 30.0})
    mount = server.mount
    real = mount.pwi.status
    bad = {"n": 0}

    async def status():
        st = await real()
        if mount.watch_glitches == 0 and bad["n"] < 1 and st.alt_deg is not None:
            bad["n"] += 1
            return dataclasses.replace(st, alt_deg=st.alt_deg - 6.0)  # "60 deg/s" down
        return st

    await asyncio.sleep(0.3)  # the watch has a baseline
    mount.pwi.status = status
    await until(lambda: _async(mount.watch_glitches >= 1), timeout=3, what="glitch seen")
    await asyncio.sleep(0.5)
    assert mount.watch_stops == 0


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_slew_the_limit_watch_stops_fails(make, backend):
    sim, server = make(backend, sim_kw={"slew_rate": 5.0, "alt": 60.0})
    tel = await device(server)
    await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=90.0, timeout=T)
    await asyncio.sleep(0.3)
    with sim.model.lock:
        sim.model.goto_altaz(5.0, 90.0)  # something else drives it past the target
    with pytest.raises(Exception, match="LIMIT"):
        await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=10, what="slew end")
    assert server.mount.watch_stops == 1
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_limit_watch_reads_again_before_stopping_a_tracking_mount(make, backend):
    """MINERVA T1, 2026-11-07 23:28: tracking steadily at 63.7 deg, PWI2
    read 77.9 for one sample, "22 deg/s" (under glitch_speed), and the
    watch stopped the mount. With nothing of ours moving it, a fast read is
    read again, and here the second read says it was not motion."""
    sim, server = make(backend, sim_kw={"alt": 80.0})
    mount = server.mount
    real = mount.pwi.status
    bad = {"n": 0}

    async def status():
        st = await real()
        if bad["n"] < 1:
            bad["n"] += 1
            # ~20 deg/s at watch_interval 0.1: under glitch_speed (30), and
            # a stop from there would coast past max_alt (85 + 1).
            return dataclasses.replace(st, alt_deg=st.alt_deg + 2.0)
        return st

    await asyncio.sleep(0.5)  # the watch has its reads
    mount.pwi.status = status
    await until(lambda: _async(bad["n"] >= 1), timeout=3, what="bad read served")
    await until(lambda: _async(mount.watch_glitches >= 1), timeout=3, what="glitch seen")
    await asyncio.sleep(0.5)
    assert mount.watch_stops == 0
    assert not any("stop" in c for c in sim.model.commands)


def test_limit_check_bounds_a_slew_toward_its_target():
    """The coast model for one axis: a slew of ours decelerating onto a
    target inside the limits is not stopped however fast it reads; past the
    target, away from it, or with no target, the full coast counts. A speed
    above slew_speed (poll jitter) coasts as slew_speed."""
    from robofast.devices.pwi_server import PWIMount, coast_deg

    cfg = config(1, "pwi2", min_alt=21.0, max_alt=83.0, watch_interval=0.5)
    m = PWIMount(None, cfg)  # type: ignore[arg-type]
    lo, hi = 20.0, 84.0
    assert coast_deg(cfg, 21.56) == coast_deg(cfg, 15.0) == 8.0 + 7.5
    # Night 1107 23:34:58: a real slew to 79.5, read at 68.11 and 21.56 deg/s.
    _near, stop, rest = m._limit_check(68.11, 21.56, lo, hi, 79.5)
    assert not stop and rest == pytest.approx(80.5)
    # With no target of ours, a runaway: stopped where the coast (clamped to
    # slew_speed: 8 + 7.5 deg) would reach past max_alt + 1.
    assert not m._limit_check(68.11, 21.56, lo, hi, None)[1]
    assert m._limit_check(70.0, 21.56, lo, hi, None)[1]
    # Past the target (plus goto_margin) and still going up: stopped.
    assert m._limit_check(81.0, 10.0, lo, hi, 79.5)[1]
    # Heading away from the target, down toward min_alt: stopped.
    assert m._limit_check(30.0, -15.0, lo, hi, 79.5)[1]
    # Down onto a target near min_alt: left alone.
    assert not m._limit_check(30.0, -15.0, lo, hi, 22.0)[1]
    # A target outside the limits bounds nothing.
    assert m._limit_check(76.0, 15.0, lo, hi, 88.0)[1]


def _overshoot(mount, start: float, gain: float):
    """PWI reads that run ahead of the real (simulated) altitude above
    ``start``, by ``gain`` of the distance climbed, and carry PWI2's own
    clock (``status.jd``): a T4-like overshoot past a target near 79 deg."""
    real = mount.pwi.status

    async def status():
        st = await real()
        jd = time.time() / 86400.0 + 2440587.5
        raw = {**st.raw, "status.jd": f"{jd:.9f}"}
        alt = st.alt_deg
        if alt > start:
            alt += gain * (alt - start)
        return dataclasses.replace(st, alt_deg=alt, raw=raw)

    mount.pwi.status = status


@pytest.mark.parametrize("trace", [False, True])
async def test_regression_20261129_limit_stop_logs_its_read_history(make, caplog, trace):
    """MINERVA T4, dry run 2026-11-28/29: the limit watch stopped five slews
    near their targets ("altitude 80.42 deg at 12.81 deg/s (would coast to
    92.66) against [21.0, 83.0]" on a goto to 79.23) while T1 and T2 made
    the same slews unstopped, and the log could not say whether T4 overshot
    or its reads came late. A stop now logs the watch's recent reads (local
    time, PWI's own clock, alt, mech az, speeds), the goto target, the
    goto_margin and the time since the slew was armed; ``trace_slews`` logs
    every read during a slew of ours, and nothing otherwise."""
    caplog.set_level("INFO", logger="robofast.devices.pwi_server")
    _sim, server = make(
        "pwi2",
        sim_kw={"slew_rate": 15.0, "alt": 40.0, "az": 180.0},
        min_alt=21.0,
        max_alt=83.0,
        trace_slews=trace,
    )
    mount = server.mount
    _overshoot(mount, 60.0, 0.15)  # reads 79.23 + 2.9 when at 79.23
    tel = await device(server)
    await tel.put("SlewToAltAzAsync", Altitude=79.23, Azimuth=180.0, timeout=T)
    with pytest.raises(Exception, match="LIMIT"):
        await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=10, what="slew end")
    assert mount.watch_stops == 1
    msgs = [(r.levelname, r.getMessage()) for r in caplog.records]
    stop = [i for i, (_lv, m) in enumerate(msgs) if m.startswith("LIMIT: altitude")]
    assert len(stop) == 1 and "would coast to" in msgs[stop[0]][1]
    level, hist = msgs[stop[0] + 1]
    assert level == "ERROR" and hist.startswith("LIMIT history (")
    head, *rows = hist.splitlines()
    assert "goto alt 79.230" in head and "goto_margin 1," in head
    assert "slew armed " in head and " s ago" in head and "pwi 24" in head
    assert 3 <= len(rows) <= 10
    # Newest last, at local offset 0 and PWI-clock offset 0; older reads
    # earlier on both clocks; the stop read shows the speeds it used.
    assert rows[-1].startswith("  dt  +0.000 pwi  +0.000 alt ")
    assert all(" dt  -" in r and " pwi  -" in r for r in rows[:-1])
    assert " v +" in rows[-1] and " v1 +" in rows[-1]
    alt_new = float(rows[-1].split(" alt ")[1].split()[0])
    # Past goto + goto_margin; the log rounds to 3 decimals, so a stop read
    # just past it (80.2301) logs as 80.230 (failed once as ">").
    assert alt_new >= 79.23 + 1.0
    traces = [m for lv, m in msgs if m.startswith("slew trace: ")]
    if not trace:
        assert not traces
    else:
        assert all(lv == "INFO" for lv, m in msgs if m.startswith("slew trace: "))
        # Every read of the slew is traced: the history's reads from the
        # first traced one on (the slew's) all appear, in order, ending with
        # the stop read. Matched read for read, not counted: a loaded host
        # reads less often (a count of 5 failed under load).
        traced = [m.split(" pwi ", 1)[1].split(" ", 1)[1].rsplit(" goto ", 1)[0] for m in traces]
        seen = [r.split(" pwi ", 1)[1].strip().split(" ", 1)[1] for r in rows]
        first = next(i for i, f in enumerate(seen) if f in traced)
        assert first < len(seen) - 1  # the stop read and one before it, at least
        assert traced[-len(seen) + first :] == seen[first:]
        assert " pwi 24" in traces[-1] and " goto 79.230/" in traces[0]
        # Still, after the stop: no motion of ours, no more trace lines.
        await asyncio.sleep(0.5)
        n = sum(r.getMessage().startswith("slew trace: ") for r in caplog.records)
        await asyncio.sleep(0.5)
        assert sum(r.getMessage().startswith("slew trace: ") for r in caplog.records) == n
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_regression_20261129_a_watch_error_is_logged_and_the_watch_carries_on(
    make, caplog, backend
):
    """PR #184's review: the limit watch caught only PWIError, so any other
    exception ended it silently and the server went on moving the mount
    unwatched. An unexpected error in one read is now logged at ERROR with
    its traceback, and the watch still stops a mount leaving the limits."""
    caplog.set_level("INFO", logger="robofast.devices.pwi_server")
    sim, server = make(backend, sim_kw={"slew_rate": 15.0, "alt": 50.0})
    mount = server.mount
    real = mount._watch_suspend_reason
    hit = {"n": 0}

    def once(st):
        if hit["n"] == 0:
            hit["n"] += 1
            raise RuntimeError("injected watch fault")
        return real(st)

    await asyncio.sleep(0.3)
    mount._watch_suspend_reason = once
    await until(lambda: _async(hit["n"] == 1), what="fault injected")
    await asyncio.sleep(0.5)
    errs = [r for r in caplog.records if r.getMessage().startswith("limit watch: unexpected")]
    assert len(errs) == 1 and errs[0].levelname == "ERROR"
    assert errs[0].exc_info and "injected watch fault" in str(errs[0].exc_info[1])
    assert mount.watch_state == "running" and mount.watch_down() is None
    # Something else slews it toward the horizon: the watch still stops it.
    with sim.model.lock:
        sim.model.goto_altaz(5.0, 90.0)
    await until(lambda: _async(mount.watch_stops >= 1), timeout=8, what="watch stop")
    await until(lambda: _async(not sim.model.state()["slewing"]), timeout=3, what="stopped")
    # The watch (not the slew's own end at 5 deg) stopped it, after the
    # error: a LIMIT stop is logged after the injected fault. Not the stop
    # band of test_limit_watch_stops_a_mount_going_low: a read 0.6 s late
    # at 15 deg/s ended at 17.9 deg (12-23, a nice'd -n 2 run beside a
    # night's sequencers).
    msgs = [r.getMessage() for r in caplog.records]
    fault = next(i for i, m in enumerate(msgs) if m.startswith("limit watch: unexpected"))
    assert any(m.startswith("LIMIT: altitude") for m in msgs[fault + 1 :])
    assert sim.model.state()["alt"] > 10.0
    tel = await device(server)
    st = json.loads(await tel.call("Action", "Status", "", timeout=T))
    assert st["watch_state"] == "running" and st["watch_error"] is None
    await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await tel.aclose()


async def test_regression_20261129_a_watch_failing_every_read_refuses_motion(
    make, caplog, monkeypatch
):
    """A watch that fails every read stops nothing: after WATCH_ERROR_GRACE
    (at least ten intervals) motion is refused, until it reads again."""
    import robofast.devices.pwi_server as ps

    monkeypatch.setattr(ps, "WATCH_ERROR_GRACE", 0.5)
    caplog.set_level("INFO", logger="robofast.devices.pwi_server")
    _sim, server = make("pwi4", sim_kw={"alt": 50.0})
    mount = server.mount
    real = mount._watch_suspend_reason
    broken = {"on": True}

    def flaky(st):
        if broken["on"]:
            raise RuntimeError("injected watch fault")
        return real(st)

    tel = await device(server)
    mount._watch_suspend_reason = flaky
    await until(lambda: _async(mount.watch_failing is not None), what="watch failing")
    with pytest.raises(InvalidOperationException, match="limit watch not running"):
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    st = json.loads(await tel.call("Action", "Status", "", timeout=T))
    assert "limit watch failing" in st["watch_error"] and st["watch_state"] == "running"
    # One traceback for the run, not one per read.
    errs = [r for r in caplog.records if r.getMessage().startswith("limit watch: unexpected")]
    assert len(errs) == 1
    broken["on"] = False
    await until(lambda: _async(mount.watch_failing is None), what="watch reading again")
    await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_regression_20261129_a_dead_watch_refuses_motion(make, caplog, backend):
    """If the limit watch's task ever ends while the server runs, the server
    logs CRITICAL, refuses every new motion command ("limit watch not
    running") and reports it in Action Status; Park and AbortSlew still work."""
    caplog.set_level("INFO", logger="robofast.devices.pwi_server")
    sim, server = make(backend, sim_kw={"alt": 50.0, "az": 120.0})
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    server._watch.cancel()  # the task ends, not through stop()
    await until(lambda: _async(server.mount.watch_state.startswith("dead")), what="dead")
    crit = [r for r in caplog.records if r.getMessage().startswith("LIMIT WATCH ENDED")]
    assert len(crit) == 1 and crit[0].levelname == "CRITICAL"
    n = len(sim.model.commands)
    lst = await tel.get("SiderealTime", timeout=T)
    refused = "limit watch not running"
    with pytest.raises(InvalidOperationException, match=refused):
        await tel.call("SlewToCoordinatesAsync", (lst - 1.0) % 24, 20.0, timeout=T)
    with pytest.raises(InvalidOperationException, match=refused):
        await tel.call("Action", "Offset", '{"east": 10}', timeout=T)
    with pytest.raises(InvalidOperationException, match=refused):
        await tel.call("PulseGuide", 0, 500, timeout=T)
    await tel.set("Tracking", False, timeout=T)  # stopping is always allowed
    with pytest.raises(InvalidOperationException, match=refused):
        await tel.set("Tracking", True, timeout=T)
    with pytest.raises(InvalidOperationException, match=refused):
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    with pytest.raises(InvalidOperationException, match=refused):
        await tel.put("FindHome", timeout=T)
    assert not any("goto" in c or "home" in c or "offset" in c for c in sim.model.commands[n:])
    st = json.loads(await tel.call("Action", "Status", "", timeout=T))
    assert st["watch_state"] == "dead: cancelled" and st["watch_error"] == "dead: cancelled"
    await tel.call("AbortSlew", timeout=T)
    await tel.call("Park", timeout=T)
    await until(lambda: tel.get("AtPark", timeout=T), timeout=10, what="parked")
    await tel.aclose()


def test_pwi_clock_reads_pwis_own_time_stamp():
    from robofast.devices.pwi_client import PWIStatus
    from robofast.devices.pwi_server import pwi_clock

    def st(raw):
        return PWIStatus(
            "pwi2", True, True, True, None, False, 50.0, 180.0, 1.0, 20.0,
            None, None, None, None, True, raw=raw,
        )  # fmt: skip

    assert pwi_clock(st({})) == (None, None)
    assert pwi_clock(st({"status.jd": "2461008.5"})) == ("2461008.5", 2461008.5 * 86400.0)
    assert pwi_clock(st({"status.jd": "x"})) == ("x", None)
    text, sec = pwi_clock(st({"response.timestamp_utc": "2026-11-29 03:00:00"}))
    assert text == "2026-11-29 03:00:00" and sec == 1795921200.0
    assert pwi_clock(st({"status.utc": "11/29/2026 3:00 AM"})) == ("11/29/2026 3:00 AM", None)


async def test_limit_watch_keeps_a_pwi2_slew_that_starts_late(make):
    """MINERVA T1, 2026-11-07 23:34:58: PWI2 reported the tracked mount not
    moving for a moment after a goto; the server took the slew as done,
    forgot its target, and the limit watch then stopped the real slew to
    alt 79.5 (inside [21, 83]) as a runaway. The slew stays ours until the
    mount gets there (or stall_time passes without motion)."""
    import threading

    sim, server = make(
        "pwi2", sim_kw={"slew_rate": 20.0, "alt": 40.0, "az": 180.0}, max_alt=83.0, min_alt=21.0
    )
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    lst = await tel.get("SiderealTime", timeout=T)
    ra, dec = lst % 24, SIM_LATITUDE - 10.5  # on the meridian, alt ~79.5
    alt, _ = target_altaz(ra, dec, lst, SIM_LATITUDE)
    assert 78 < alt < 81
    goto = sim.model.goto_radec

    def late(r, d):  # PWI2 starts moving 1 s after the goto
        threading.Timer(1.0, goto, (r, d)).start()

    sim.model.goto_radec = late  # type: ignore[method-assign]
    await tel.call("SlewToCoordinatesAsync", ra, dec, timeout=T)
    await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=20, what="slew end")
    assert server.mount.watch_stops == 0
    assert abs(sim.model.state()["alt"] - alt) < 0.5
    await tel.aclose()


def _pwi2_get(sim: PWISim, query: str) -> None:
    """A command sent straight to the simulated PWI2 (not through robofast)."""
    with socket.create_connection(("127.0.0.1", sim.port), timeout=T) as c:
        c.sendall(f"GET /?{query} HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n".encode())
        while c.recv(65536):
            pass


async def test_limit_watch_leaves_pwi2s_own_home_after_a_power_cycle(make, caplog):
    """MINERVA T2, 2026-11-09: after a controller power cycle PWI2's
    encoders read ~0 deg until homed. A findhome sent to PWI2 directly (not
    through the server) searched downward from 0-18 deg; the limit watch read
    that as below min_alt 21 and sent stop, aborting every altitude home.
    Unhomed, or while PWI finds home, the alt/az are not sky positions: the
    watch stands aside, says so once, and resumes when the mount is homed."""
    caplog.set_level("INFO", logger="robofast.devices.pwi_server")
    sim, server = make(
        "pwi2",
        sim_kw={"slew_rate": 3.0, "home_search": 4.0, "home_alt": 45.85},
        min_alt=21.0,
        max_alt=83.0,
    )
    mount = server.mount
    await asyncio.sleep(0.3)  # the watch runs against a homed mount
    assert mount.watch_suspended is None
    with sim.model.lock:
        sim.model.power_cycle()
    await until(lambda: _async(mount.watch_suspended is not None), what="watch suspended")
    assert "encoders_have_been_set" in mount.watch_suspended
    tel = await device(server)
    st = json.loads(await tel.call("Action", "Status", "", timeout=T))
    assert st["watch_suspended"] == mount.watch_suspended and st["homed"] is False
    # The operator connects, enables and homes in PWI2 itself.
    _pwi2_get(sim, "device=mount&cmd=connect")
    _pwi2_get(sim, "device=mount&cmd=enable")
    # robofast's own moves stay refused while unhomed.
    with pytest.raises(InvalidOperationException, match="not homed"):
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    _pwi2_get(sim, "device=mount&cmd=findhome")
    await until(lambda: _async(sim.model.alt < -1.0), timeout=3, what="home search under way")
    await until(lambda: _async(sim.model.homed), timeout=8, what="PWI2 home done")
    assert abs(sim.model.alt - 45.85) < 1e-6
    assert mount.watch_stops == 0
    assert not [c for c in sim.model.commands if c.endswith(":stop")]
    await until(lambda: _async(mount.watch_suspended is None), what="watch resumed")
    st = json.loads(await tel.call("Action", "Status", "", timeout=T))
    assert st["watch_suspended"] is None and st["homed"] is True
    logs = [r.getMessage() for r in caplog.records]
    assert sum(m.startswith("limit watch suspended") for m in logs) == 1
    assert sum(m.startswith("limit watch resumed") for m in logs) == 1
    assert not [m for m in logs if m.startswith("LIMIT")]
    # Homed again: the watch stops a mount going below the limit, as ever.
    with sim.model.lock:
        sim.model.slew_rate = 15.0
        sim.model.goto_altaz(5.0, 90.0)
    await until(lambda: _async(mount.watch_stops >= 1), timeout=8, what="watch stop")
    await until(lambda: _async(not sim.model.state()["slewing"]), timeout=3, what="stopped")
    assert sim.model.state()["alt"] > 21.0
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_limit_watch_stands_aside_while_unhomed(make, backend):
    """Unhomed (PWI2 encoders not set; PWI4 not homed by its flag, or with no
    flag and no robofast home record) the watch stops nothing, whatever moves
    the mount; the same move of a homed mount is stopped (the tests above)."""
    sim, server = make(backend, sim_kw={"slew_rate": 5.0, "alt": 24.0, "homed": False})
    mount = server.mount
    await until(lambda: _async(mount.watch_suspended is not None), what="watch suspended")
    with sim.model.lock:
        sim.model.goto_altaz(5.0, 90.0)  # something else drives it low
    await until(lambda: _async(not sim.model.state()["slewing"]), timeout=8, what="move done")
    assert abs(sim.model.state()["alt"] - 5.0) < 0.01
    assert mount.watch_stops == 0


async def test_pwi2_slew_ends_on_target_although_moving_sticks(make):
    """MINERVA T1, 2026-11-07 23:16:52: after a PWI2 restart its mount
    ``moving`` stuck True; a slew that had arrived (tracking on the target)
    was taken for a stall and the mount stopped. A slew that is on its
    target and not moving is done, whatever ``moving`` says, and Slewing
    stays False after."""
    sim, server = make("pwi2", sim_kw={"stuck_moving": True}, stall_time=0.5)
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    lst = await tel.get("SiderealTime", timeout=T)
    ra, dec = (lst - 1.0) % 24, 20.0
    await tel.call("SlewToCoordinatesAsync", ra, dec, timeout=T)
    await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=30, what="slew end")
    assert abs(await tel.get("Declination", timeout=T) - dec) < 0.5
    await asyncio.sleep(1.0)
    assert not await tel.get("Slewing", timeout=T)
    assert server.mount.slew_error is None
    assert not any("stop" in c for c in sim.model.commands)
    assert sim.model.state()["tracking"]
    await tel.aclose()


async def test_pwi2_stuck_moving_still_catches_a_stalled_slew(make):
    """moving stuck True, and the mount really stuck short of its target (an
    obstruction): still a stall, stopped and reported."""
    sim, server = make(
        "pwi2",
        sim_kw={"stuck_moving": True, "az": 200.0, "alt": 40.0, "az_mech_min": 170.0},
        stall_time=0.5,
        stall_move=0.05,
    )
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    lst = await tel.get("SiderealTime", timeout=T)
    await tel.call("SlewToCoordinatesAsync", (lst + 2.0) % 24, 20.0, timeout=T)  # east
    with pytest.raises(Exception, match="no progress"):
        await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=20, what="slew")
    assert any("stop" in c for c in sim.model.commands)
    await tel.aclose()


async def test_pwi2_alt_az_slew_and_home_leave_the_mount_not_tracking(make):
    """MINERVA T1, 2026-11-09: PWI2's alt/az move (and its home) turn
    tracking on, so Tracking read True after a SlewToAltAzAsync to alt 25
    az 0 sent with tracking off. ASCOM: no tracking after SlewToAltAz; the
    server turns it off once the slew (or home) of ours is done."""
    sim, server = make(
        "pwi2", sim_kw={"altaz_tracks": True, "slew_rate": 10.0, "alt": 40.0, "az": 120.0}
    )
    tel = await device(server)
    await tel.set("Tracking", False, timeout=T)
    await tel.put("SlewToAltAzAsync", Altitude=25.0, Azimuth=10.0, timeout=T)
    await asyncio.sleep(0.5)
    assert sim.model.state()["tracking"]  # PWI2 tracks during the move
    await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=30, what="slew end")
    await until(lambda: _not(tel.get("Tracking", timeout=T)), timeout=5, what="tracking off")
    st = sim.model.state()
    assert not st["tracking"]
    assert abs(st["alt"] - 25.0) < 0.1 and abs((st["az"] - 10.0 + 180) % 360 - 180) < 0.1
    assert server.mount.slew_error is None
    # FindHome: PWI2 leaves it tracking too; off once the home is done.
    await tel.call("FindHome", timeout=T)
    assert sim.model.state()["tracking"]
    await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=30, what="home end")
    await until(lambda: _not(tel.get("Tracking", timeout=T)), timeout=5, what="tracking off")
    assert not sim.model.state()["tracking"] and sim.model.state()["homed"]
    await tel.aclose()


async def test_pwi2_noisy_mount_is_neither_stalled_nor_done_early(make):
    """PWI2 judges ``moving`` by the servo residuals (legacy
    cdk700.inPosition: "Telescope moving after it said it was done";
    windshake): on its target a noisy mount's ``moving`` flickers. The slew
    is not done on a single "done" read (a settle re-read must agree), is
    never taken for a stall, and ends after ``slew_noisy_time`` on the
    target; Status reports the flickers and PWI2's rms residuals."""
    import json

    sim, server = make("pwi2", stall_time=0.5, slew_settle=0.5, slew_noisy_time=2.0)
    sim.model.moving_flicker = [False, True]  # every other read
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    lst = await tel.get("SiderealTime", timeout=T)
    ra, dec = (lst - 1.0) % 24, 20.0
    await tel.call("SlewToCoordinatesAsync", ra, dec, timeout=T)
    arrived = None
    t0 = time.monotonic()
    while await tel.get("Slewing", timeout=T):
        if arrived is None and not sim.model.state()["slewing"]:
            arrived = time.monotonic()
        assert time.monotonic() - t0 < 30, "slew never ended"
        await asyncio.sleep(0.05)
    assert arrived is not None, "Slewing went False before the mount arrived"
    assert time.monotonic() - arrived > 1.5  # waited out the flicker, not the first "done"
    assert server.mount.slew_error is None
    assert not any("stop" in c for c in sim.model.commands)
    assert server.mount.moving_flickers > 0
    st = json.loads(await tel.call("Action", "Status", "", timeout=T))
    assert st["moving_flickers"] > 0 and st["rms_error_arcsec"] == {"alt": 0.1, "az": 0.1}
    await asyncio.sleep(0.5)
    assert not await tel.get("Slewing", timeout=T)  # a flicker after the end is not a slew
    await tel.aclose()


async def test_pwi2_slew_done_needs_a_settle_re_read(make):
    """A steady PWI2: done only once ``moving`` has read False across
    ``slew_settle`` on the target."""
    sim, server = make("pwi2", slew_settle=1.5)
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    lst = await tel.get("SiderealTime", timeout=T)
    await tel.call("SlewToCoordinatesAsync", (lst - 0.5) % 24, 25.0, timeout=T)
    arrived = None
    t0 = time.monotonic()
    while await tel.get("Slewing", timeout=T):
        if arrived is None and not sim.model.state()["slewing"]:
            arrived = time.monotonic()
        assert time.monotonic() - t0 < 30, "slew never ended"
        await asyncio.sleep(0.05)
    assert arrived is not None and time.monotonic() - arrived >= 1.2
    assert server.mount.slew_error is None and server.mount.moving_flickers == 0
    await tel.aclose()


async def test_pwi2_motor_error_fails_the_slew_at_once(make):
    """A drive error code during a slew (legacy cdk700.inPosition returned
    False on any): the mount is stopped and Slewing raises the reason."""
    sim, server = make("pwi2", sim_kw={"slew_rate": 2.0})
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    lst = await tel.get("SiderealTime", timeout=T)
    await tel.call("SlewToCoordinatesAsync", (lst - 1.0) % 24, 10.0, timeout=T)
    await asyncio.sleep(0.4)
    with sim.model.lock:
        sim.model.motor_errors["alt"] = (5, "Position error exceeded")
    with pytest.raises(Exception, match="altitude drive error 5"):
        await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=5, what="slew")
    assert any("stop" in c for c in sim.model.commands)
    await tel.aclose()


async def test_pwi2_done_but_off_target_fails(make):
    """PWI2 takes a goto and never moves (tracked, ``moving`` False): not a
    finished slew. After ``slew_arrive_timeout`` the slew has failed."""
    sim, server = make("pwi2", slew_arrive_timeout=1.5)
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    lst = await tel.get("SiderealTime", timeout=T)
    sim.model.goto_radec = lambda r, d: None  # type: ignore[method-assign]
    await tel.call("SlewToCoordinatesAsync", (lst - 2.0) % 24, 10.0, timeout=T)
    await asyncio.sleep(1.0)
    assert await tel.get("Slewing", timeout=T)  # it may yet start (PWI2 starts late)
    with pytest.raises(Exception, match="from its target"):
        await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=10, what="slew")
    await tel.aclose()


async def test_pwi2_tracking_off_waits_for_an_alt_az_slew_to_arrive(make):
    """MINERVA T1, 2026-11-08: the rehearsal's end action slewed to alt 25
    az 0 and sent tracking off ~2 s later; PWI2 (reporting tracking on during
    the move) halted the slew midway. Tracking off during an alt/az slew of
    ours is sent once the mount is on the target."""
    sim, server = make(
        "pwi2", sim_kw={"altaz_tracks": True, "slew_rate": 10.0, "alt": 40.0, "az": 120.0}
    )
    tel = await device(server)
    await tel.put("SlewToAltAzAsync", Altitude=25.0, Azimuth=10.0, timeout=T)
    await asyncio.sleep(0.5)
    assert sim.model.state()["tracking"]  # as PWI2 reports it mid-move
    await tel.set("Tracking", False, timeout=T)  # mid-slew
    await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=30, what="slew end")
    st = sim.model.state()
    assert abs(st["alt"] - 25.0) < 0.1 and abs((st["az"] - 10.0 + 180) % 360 - 180) < 0.1
    await until(lambda: _not(tel.get("Tracking", timeout=T)), timeout=5, what="tracking off")
    assert server.mount.slew_error is None
    await tel.aclose()


async def _async(v):
    return v


@pytest.mark.parametrize("backend", BACKENDS)
async def test_select_port_focuser_rotator(make, backend):
    sim, server = make(backend)
    tel = await device(server)
    foc = await device(server, "focuser")
    rot = await device(server, "rotator")
    with pytest.raises(InvalidValueException):
        await tel.call("Action", "SelectPort", "3", timeout=T)
    with pytest.raises(ActionNotImplementedException):
        await tel.call("Action", "Nope", "", timeout=T)
    await foc.call("Move", 20000, timeout=T)
    await until(lambda: _not(foc.get("IsMoving", timeout=T)), what="focus")
    assert await foc.get("Position", timeout=T) == 20000
    with pytest.raises(InvalidValueException):
        await foc.call("Move", 50, timeout=T)  # below focus_min
    await rot.put("MoveMechanical", Position=45.0, timeout=T)
    await until(lambda: _not(rot.get("IsMoving", timeout=T)), what="rotator")
    assert abs(await rot.get("MechanicalPosition", timeout=T) - 45.0) < 0.01
    out = json.loads(await tel.call("Action", "SelectPort", "fau", timeout=T))
    assert out == {"port": 2, "moved": True}
    assert sim.model.state()["m3_port"] == 2
    await foc.call("Move", 21000, timeout=T)
    await until(lambda: _not(foc.get("IsMoving", timeout=T)), what="focus 2")
    assert sim.model.focusers[2].pos == 21000 and sim.model.focusers[1].pos == 20000
    if backend == "pwi4":
        # PWI4 reports only Rotator index 0 (port 1).
        with pytest.raises(Exception, match="only port 1"):
            await rot.get("MechanicalPosition", timeout=T)
    else:
        assert abs(await rot.get("MechanicalPosition", timeout=T)) < 0.01
    out = json.loads(await tel.call("Action", "SelectPort", "2", timeout=T))
    assert out == {"port": 2, "moved": False}
    for c in (tel, foc, rot):
        await c.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_offset_and_pulse_guide(make, backend):
    sim, server = make(backend)
    tel = await device(server)
    with pytest.raises(InvalidOperationException, match="tracking"):
        await tel.call("Action", "Offset", '{"east": 10}', timeout=T)
    await tel.set("Tracking", True, timeout=T)
    ra0, dec0 = sim.model.radec
    await tel.call("Action", "Offset", '{"east": 0, "north": 36}', timeout=T)
    assert abs(sim.model.radec[1] - dec0 - 0.01) < 1e-9
    with pytest.raises(InvalidValueException):
        await tel.call("Action", "Offset", '{"north": 6000}', timeout=T)
    await tel.call("PulseGuide", 1, 2000, timeout=T)  # south, 2 s at 7.5"/s
    assert await tel.get("IsPulseGuiding", timeout=T)
    assert abs(sim.model.radec[1] - dec0 - 0.01 + 15 / 3600) < 1e-9
    await tel.call("PulseGuide", 2, 1000, timeout=T)  # east: RA coordinate + 7.5"
    assert abs((sim.model.radec[0] - ra0) * 15 * 3600 - 7.5) < 1e-6
    await tel.aclose()


async def visible(tel) -> tuple[float, float]:
    """An RA/Dec an hour east of the meridian at Dec 20: inside the limits."""
    lst = await tel.get("SiderealTime", timeout=T)
    return (lst - 1.0) % 24, 20.0


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_slew_waits_for_pwi_to_report_tracking(make, backend):
    """Night 2026-11-09: T2's PWI2 still read tracking off 6 s after
    ``tracking on`` and the slew was refused; the server now re-reads."""
    sim, server = make(backend)
    sim.model.tracking_report_lag = 1.5
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    assert not sim.model.tracking_reported()
    t0 = time.monotonic()
    await tel.call("SlewToCoordinatesAsync", *(await visible(tel)), timeout=T)
    assert time.monotonic() - t0 >= 1.0 and sim.model.tracking_reported()
    await tel.call("Action", "Offset", '{"north": 1}', timeout=T)
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_tracking_that_never_comes_is_refused_after_the_settle(make, backend):
    sim, server = make(backend, tracking_settle=0.6)
    sim.model.tracking_report_lag = 60.0
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    with pytest.raises(InvalidOperationException, match="after tracking on"):
        await tel.call("SlewToCoordinatesAsync", *(await visible(tel)), timeout=T)
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_tracking_never_asked_is_refused_at_once(make, backend):
    _sim, server = make(backend)
    tel = await device(server)
    t0 = time.monotonic()
    with pytest.raises(InvalidOperationException, match="tracking is off"):
        await tel.call("SlewToCoordinatesAsync", *(await visible(tel)), timeout=T)
    assert time.monotonic() - t0 < 1.0
    await tel.aclose()


async def test_hung_pwi_is_bounded(make):
    sim, server = make("pwi4")
    tel = await device(server)
    sim.set_mode("hang")
    await asyncio.sleep(0.3)  # past the status cache
    t0 = time.monotonic()
    with pytest.raises(Exception):  # noqa: B017 -- the timeout, as an Alpaca error
        await tel.get("Altitude", timeout=10)
    assert time.monotonic() - t0 < 6.0
    sim.set_mode("ok")
    await tel.aclose()


# -- the jog tool ----------------------------------------------------------------------------


class _Out(list):
    def __call__(self, text: str) -> None:
        self.append(text)


async def _no(prompt: str) -> bool:
    return False


async def _yes(prompt: str) -> bool:
    return True


def jog_for(sim: PWISim, backend: str, confirm=_yes, **kw) -> tuple[Jog, _Out, PWIConfig]:
    cfg = config(sim.port, backend, **kw)
    client = make_client(backend, "127.0.0.1", sim.port, timeout=1.0)
    out = _Out()
    return Jog(cfg, client, out=out, confirm=confirm, poll=0.05), out, cfg


@pytest.mark.parametrize("backend", BACKENDS)
async def test_jog_altaz_arrives(backend):
    sim = PWISim(
        backend, ready=True, slew_rate=2.0, alt=40.0, az=100.0, homed=True, report_homed=True
    ).start()
    jog, out, _ = jog_for(sim, backend)
    try:
        assert await jog.altaz(0.5, -0.3)
        st = sim.model.state()
        assert abs(st["alt"] - 40.5) < 1e-3 and abs(st["az"] - 99.7) < 1e-3
        assert any(line.startswith("PLAN") for line in out) and out[-1] == "arrived"
    finally:
        await jog.pwi.aclose()
        sim.stop()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_jog_not_confirmed_sends_nothing(backend):
    sim = PWISim(backend, ready=True, homed=True, report_homed=True).start()
    jog, _out, _ = jog_for(sim, backend, confirm=_no)
    try:
        assert not await jog.altaz(0.5, 0.0)
        assert sim.model.commands == []
    finally:
        await jog.pwi.aclose()
        sim.stop()


def test_jog_plans_refuse():
    from robofast.devices.pwi_client import parse_pwi4_status
    from robofast.devices.pwi_sim import CDK700Model, pwi4_status

    m = CDK700Model(ready=True, alt=20.5, az=359.8)
    cfg = config(1, "pwi4")
    st = parse_pwi4_status(pwi4_status(m))
    with pytest.raises(JogRefused, match="max_jog_deg"):
        plan_altaz(cfg, st, 1.5, 0)
    with pytest.raises(JogRefused, match="outside"):
        plan_altaz(cfg, st, -0.6, 0)  # 19.9 < min_alt 20
    with pytest.raises(JogRefused, match="crosses 0/360"):
        plan_altaz(cfg, st, 0.2, 0.5)
    assert plan_altaz(cfg, st, 0.5, -0.5) == (21.0, pytest.approx(359.3))
    with pytest.raises(JogRefused, match="tracking"):
        plan_radec(cfg, st, 10, 0)
    m.set_tracking(True)
    st = parse_pwi4_status(pwi4_status(m))
    with pytest.raises(JogRefused, match="tracking is on"):
        plan_altaz(cfg, st, 0.1, 0)
    assert plan_radec(cfg, st, 0, 36) == pytest.approx(0.01)
    m2 = CDK700Model(ready=False)
    with pytest.raises(JogRefused, match="not connected"):
        plan_altaz(cfg, parse_pwi4_status(pwi4_status(m2)), 0.1, 0)


@pytest.mark.parametrize("backend", BACKENDS)
async def test_jog_stops_a_runaway(backend):
    """PWI goes further than planned: the jog sends stop."""
    sim = PWISim(
        backend, ready=True, slew_rate=3.0, alt=40.0, az=100.0, homed=True, report_homed=True
    ).start()
    jog, out, _ = jog_for(sim, backend)
    real = jog.pwi.goto_altaz

    async def wrong(alt, az):  # as if PWI took the long way round
        return await real(alt + 5.0, az)

    jog.pwi.goto_altaz = wrong  # type: ignore[method-assign]
    try:
        assert not await jog.altaz(0.5, 0.0)
        assert any(line.startswith("STOP") for line in out)
        st = sim.model.state()
        assert not st["slewing"] and st["alt"] < 41.5
    finally:
        await jog.pwi.aclose()
        sim.stop()


async def test_jog_cancel_sends_stop():
    sim = PWISim(
        "pwi4", ready=True, slew_rate=0.5, alt=40.0, az=100.0, homed=True, report_homed=True
    ).start()
    jog, out, _ = jog_for(sim, "pwi4")
    try:
        task = asyncio.ensure_future(jog.altaz(1.0, 0.0))
        await wait_until(lambda: sim.model.state()["slewing"], timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert "STOP (interrupted)" in out
        assert not sim.model.state()["slewing"]
    finally:
        await jog.pwi.aclose()
        sim.stop()


def test_jog_cli_status_and_stop(tmp_path, capsys):
    sim = PWISim("pwi2", ready=True).start()
    try:
        p = tmp_path / "c.json"
        cfg = json.loads((ROOT / "sites/minerva/remote/t1_pwi2.json").read_text())
        cfg["pwi"]["port"] = sim.port
        cfg["allow_hardware"] = False  # a simulator needs no gate
        p.write_text(json.dumps(cfg))
        log = tmp_path / "jog.log"
        for args in (["status"], ["stop"]):
            with pytest.raises(SystemExit) as e:
                jog_main(["--config", str(p), "--log", str(log), *args])
            assert e.value.code == 0
        assert sim.model.commands == ["mount:stop"]
        text = log.read_text()
        assert "STOP (requested)" in text and "alt " in text
    finally:
        sim.stop()


def test_pwi4_client_and_pwi2_client_are_backends():
    assert PWI4Client.backend == "pwi4" and PWI2Client.backend == "pwi2"


# -- homing -----------------------------------------------------------------------------


@pytest.mark.parametrize("backend", BACKENDS)
async def test_moves_refused_unhomed_unless_override(make, backend):
    sim, server = make(backend, sim_kw={"homed": False})
    tel = await device(server)
    with pytest.raises(InvalidOperationException, match="homed"):
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    with pytest.raises(InvalidOperationException, match="homed"):
        await tel.set("Tracking", True, timeout=T)
    with pytest.raises(InvalidOperationException, match="homed"):
        await tel.call("Park", timeout=T)
    assert not any("goto" in c or "move" in c or "tracking" in c for c in sim.model.commands)
    await tel.aclose()
    # The config flag alone is not enough...
    _, server2 = make(backend, sim_kw={"homed": False}, allow_unhomed_moves=True)
    tel2 = await device(server2)
    with pytest.raises(InvalidOperationException, match="homed"):
        await tel2.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await tel2.aclose()
    # ... config AND --allow-unhomed.
    sim3, server3 = make(
        backend, sim_kw={"homed": False}, allow_unhomed_moves=True, allow_unhomed=True
    )
    tel3 = await device(server3)
    await tel3.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await until(lambda: _not(tel3.get("Slewing", timeout=T)), what="slew end")
    assert abs(sim3.model.state()["alt"] - 40.0) < 0.01
    await tel3.aclose()


async def test_pwi4_without_homed_flag_counts_as_unhomed_until_homed_here(make):
    _, server = make("pwi4", sim_kw={"report_homed": False})
    tel = await device(server)
    with pytest.raises(InvalidOperationException, match="homed state unknown"):
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await tel.put("FindHome", timeout=T)
    await until(lambda: tel.get("AtHome", timeout=T), what="home")
    await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_find_home_needs_opt_in_and_never_happens_implicitly(make, backend):
    sim, server = make(backend, ready=False, sim_kw={"homed": False}, allow_find_home=False)
    tel = await device(server)
    assert not await tel.get("CanFindHome", timeout=T)
    with pytest.raises(NotImplementedException):
        await tel.put("FindHome", timeout=T)
    with pytest.raises(NotImplementedException):
        await tel.call("Action", "FindHome", "both", timeout=T)
    await tel.call("Action", "MountConnect", "", timeout=T)
    await tel.call("Action", "MotorsEnable", "", timeout=T)
    with pytest.raises(InvalidOperationException):
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    with pytest.raises(InvalidOperationException):
        await tel.set("Tracking", True, timeout=T)
    await tel.call("Action", "Stop", "", timeout=T)
    await asyncio.sleep(0.3)
    assert not any("home" in c for c in sim.model.commands)
    assert sim.model.state()["axes_homed"] == [False, False]
    await tel.aclose()


async def test_find_home_one_axis(make):
    sim, server = make("pwi4", sim_kw={"homed": False})
    tel = await device(server)
    await tel.call("Action", "FindHome", "1", timeout=T)
    await until(lambda: _async(sim.model.state()["axes_homed"] == [False, True]), what="alt")
    assert "/mount/findhome?axis=1" in sim.model.commands
    await until(lambda: _not(tel.get("Slewing", timeout=T)), what="alt done")
    with pytest.raises(InvalidOperationException, match="homed"):  # azimuth still unhomed
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await tel.call("Action", "FindHome", "0", timeout=T)
    await until(lambda: _async(sim.model.state()["homed"]), what="az")
    await until(lambda: _not(tel.get("Slewing", timeout=T)), what="home done")
    await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await tel.aclose()


async def test_find_home_one_axis_needs_pwi4_417(make):
    _, server = make("pwi4", sim_kw={"version": "4.1.6.0"})  # T1 today
    tel = await device(server)
    with pytest.raises(InvalidOperationException, match=r"4\.1\.7"):
        await tel.call("Action", "FindHome", "0", timeout=T)
    await tel.aclose()
    _, server2 = make("pwi2")
    tel2 = await device(server2)
    with pytest.raises(InvalidOperationException, match=r"4\.1\.7"):
        await tel2.call("Action", "FindHome", "1", timeout=T)
    await tel2.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_jog_refuses_unhomed_unless_override(backend):
    sim = PWISim(backend, ready=True, homed=False, alt=40.0, az=100.0).start()
    jog, out, _ = jog_for(sim, backend)
    try:
        with pytest.raises(JogRefused, match="allow-unhomed"):
            await jog.altaz(0.2, 0.0)
        assert sim.model.commands == []
        jog.unhomed_ok = True
        assert await jog.altaz(0.2, 0.0)
        assert any("UNHOMED MOVE" in line for line in out)
    finally:
        await jog.pwi.aclose()
        sim.stop()


async def test_jog_home_one_axis_then_the_other():
    sim = PWISim("pwi4", ready=True, report_homed=True, slew_rate=20.0, home_time=0.2).start()
    jog, out, _ = jog_for(sim, "pwi4")
    try:
        assert await jog.home(1)
        assert sim.model.state()["axes_homed"] == [False, True]
        assert await jog.home(0)
        assert sim.model.state()["homed"]
        assert any("FIND HOME, ALTITUDE" in line for line in out)
        assert any(line.startswith("PWI (pwi4) version 4.1.8.0") for line in out)
    finally:
        await jog.pwi.aclose()
        sim.stop()


async def test_jog_home_stops_if_the_other_axis_moves():
    """A PWI4 that ignored the axis parameter homes both: the jog stops it."""
    sim = PWISim("pwi4", ready=True, slew_rate=2.0, alt=40.0, az=100.0).start()
    jog, out, _ = jog_for(sim, "pwi4")
    real = jog.pwi.find_home

    async def both(axis=None):
        return await real(None)

    jog.pwi.find_home = both  # type: ignore[method-assign]
    try:
        assert not await jog.home(0)
        assert any("the other axis moved" in line for line in out)
        assert not sim.model.state()["slewing"]
    finally:
        await jog.pwi.aclose()
        sim.stop()


async def test_jog_home_refusals():
    sim = PWISim("pwi2", ready=True).start()
    jog, _, _ = jog_for(sim, "pwi2")
    try:
        with pytest.raises(JogRefused, match=r"4\.1\.7"):
            await jog.home(0)
        assert not await Jog(jog.cfg, jog.pwi, out=_Out(), confirm=_no).home(None)
        assert sim.model.commands == []
    finally:
        await jog.pwi.aclose()
        sim.stop()


# -- real-hardware behaviour of PWI4 4.1.6 (docs/pwi.md) --------------------------------------


async def test_slew_beyond_pwi4s_own_limit_fails_and_stops(make):
    """PWI4 takes a goto below its own altitude limit, stops at the limit and
    reports slewing forever: the server stops it and Slewing says why."""
    sim, server = make(
        "pwi4", sim_kw={"pwi_min_alt": 25.0, "alt": 40.0}, stall_time=0.5, slew_report_min=0.1
    )
    tel = await device(server)
    await tel.put("SlewToAltAzAsync", Altitude=22.0, Azimuth=90.0, timeout=T)
    with pytest.raises(Exception, match="beyond PWI's own axis limits"):
        await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=10, what="slew")
    st = sim.model.state()
    assert not st["slewing"] and abs(st["alt"] - 25.0) < 0.01
    assert "/mount/stop" in sim.model.commands
    # Sticky until the next command.
    with pytest.raises(Exception, match="slew failed"):
        await tel.get("Slewing", timeout=T)
    await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=90.0, timeout=T)
    await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=10, what="slew 2")
    assert abs(sim.model.state()["alt"] - 40.0) < 0.01
    await tel.aclose()


async def test_jog_stops_a_slew_stuck_at_pwi4s_limit():
    sim = PWISim(
        "pwi4", ready=True, homed=True, report_homed=True, alt=30.0, az=100.0, pwi_min_alt=29.5
    ).start()
    jog, out, _ = jog_for(sim, "pwi4", stall_time=0.5)
    try:
        assert not await jog.altaz(-1.0, 0.0)
        assert any("beyond PWI's own axis limits" in line for line in out)
        assert not sim.model.state()["slewing"]
    finally:
        await jog.pwi.aclose()
        sim.stop()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_select_port_resends_an_ignored_m3_goto(make, backend):
    sim, server = make(backend, m3_resend_after=0.5)
    tel = await device(server)
    sim.model.m3_drops = 1
    out = json.loads(await tel.call("Action", "SelectPort", "2", timeout=10))
    assert out == {"port": 2, "moved": True}
    assert server.mount.m3_resends == 1
    assert "m3_goto" in sim.model.state()["ignored"]
    # Every goto ignored: bounded retries, then an error and m3 stop.
    sim.model.m3_drops = 10
    with pytest.raises(Exception, match="M3 not at port 1"):
        await tel.call("Action", "SelectPort", "1", timeout=20)
    gotos = [c for c in sim.model.commands if "m3" in c and ("goto" in c or "select" in c)]
    assert len(gotos) == 2 + 3  # two for port 2, then 1 + m3_retries (2) for port 1
    assert any("m3" in c and "stop" in c for c in sim.model.commands)
    await tel.aclose()


def test_pwi4_m3_port_minus_one_is_moving():
    st = parse_pwi4_status(
        "pwi4.version=4.1.6.0\nmount.is_connected=true\nmount.altitude_degs=40\n"
        "mount.azimuth_degs=100\nmount.ra_apparent_hours=1\nmount.dec_apparent_degs=2\n"
        "m3.exists=1\nm3.port=-1\n"
    )
    assert st.m3_port == 0 and st.m3_moving


HOME = {"home_alt": 60.0, "home_az": 180.0}  # the simulator's home


async def test_pwi4_home_is_recorded_and_survives_a_server_restart(make):
    sim, server = make("pwi4", sim_kw={"report_homed": False, "homed": False}, **HOME)
    path = server.config.home_record
    tel = await device(server)
    await tel.put("FindHome", timeout=T)
    await until(lambda: tel.get("AtHome", timeout=T), what="home")
    assert HomeRecord(path).axes(await server.mount.pwi.status()) == {0, 1}
    await tel.aclose()
    server.stop()
    # A new server (same record) may move at once.
    server2 = PWIServer(config(sim.port, "pwi4", home_record=path, **HOME)).start()
    try:
        tel2 = await device(server2)
        await tel2.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
        await until(lambda: _not(tel2.get("Slewing", timeout=T)), what="slew")
        # A controller power cycle: encoders read 0, PWI disconnected.
        sim.model.power_cycle()
        await until(lambda: _async(not Path(path).exists()), what="record dropped")
        sim.model.connect()
        sim.model.enable()
        with sim.model.lock:
            sim.model.alt, sim.model.az = 40.0, 100.0  # even if moved away since
        with pytest.raises(InvalidOperationException, match="homed state unknown"):
            await tel2.put("SlewToAltAzAsync", Altitude=45.0, Azimuth=100.0, timeout=T)
        await tel2.aclose()
    finally:
        server2.stop()


async def test_pwi4_home_ending_elsewhere_is_not_counted(make):
    """PWI4 can abort its fine search and stop away from home."""
    _, server = make(
        "pwi4", sim_kw={"report_homed": False, "homed": False}, home_alt=50.0, home_az=180.0
    )
    tel = await device(server)
    await tel.put("FindHome", timeout=T)
    await until(lambda: tel.get("AtHome", timeout=T), what="home")
    with pytest.raises(InvalidOperationException, match="homed state unknown"):
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    assert HomeRecord(server.config.home_record).load() is None
    await tel.aclose()


async def test_jog_home_records_and_forget_home():
    sim = PWISim("pwi4", ready=True, slew_rate=20.0, home_time=0.2, version="4.1.6.0").start()
    jog, out, cfg = jog_for(sim, "pwi4", **HOME)
    try:
        with pytest.raises(JogRefused, match="NOT REPORTED"):
            await jog.altaz(0.5, 0.0)
        assert await jog.home(None)
        assert any("home recorded" in line for line in out)
        assert await jog.altaz(-0.5, 0.0)  # no override needed now
        # A second jog process sees the same record.
        jog2, _, _ = jog_for(sim, "pwi4", home_record=cfg.home_record, **HOME)
        assert await jog2.altaz(0.5, 0.0)
        await jog2.pwi.aclose()
        jog.forget_home()
        with pytest.raises(JogRefused, match="NOT REPORTED"):
            await jog.altaz(0.5, 0.0)
        # A record from another PWI version does not count.
        await jog.home(None)
        sim.model.version = "4.1.7.0"
        with pytest.raises(JogRefused, match="NOT REPORTED"):
            await jog.altaz(0.5, 0.0)
    finally:
        await jog.pwi.aclose()
        sim.stop()


async def test_jog_home_without_configured_home_is_not_recorded():
    sim = PWISim("pwi4", ready=True, slew_rate=20.0, home_time=0.2).start()
    jog, out, cfg = jog_for(sim, "pwi4")
    try:
        assert not await jog.home(None)
        assert any("home NOT recorded" in line and "home_alt" in line for line in out)
        assert HomeRecord(cfg.home_record).load() is None
    finally:
        await jog.pwi.aclose()
        sim.stop()


def test_encoders_reset_needs_both_axes_near_zero():
    st = parse_pwi4_status(
        "pwi4.version=4.1.6.0\nmount.is_connected=true\nmount.altitude_degs=0.01\n"
        "mount.azimuth_degs=359.9\nmount.ra_apparent_hours=1\nmount.dec_apparent_degs=2\n"
    )
    assert encoders_reset(st)
    st.alt_deg = 25.0  # parked at az 0 is not a reset
    assert not encoders_reset(st)


# -- the azimuth wrap, stalls, park timeout, disabled axes ----------------------------------

WRAP = {"az_wrap_min": -90.0, "az_wrap_max": 450.0}


async def test_park_at_az_0_goes_the_short_legal_way(make):
    """From mechanical 281, PWI4's default wrap (0..360) would take az 0 the
    long way to mechanical 0; robofast sets the wrap so it goes to 360."""
    sim, server = make("pwi4", sim_kw={"az": 281.0, "alt": 46.0}, park_az=0.0, **WRAP)
    tel = await device(server)
    await tel.call("Park", timeout=T)
    await until(lambda: tel.get("AtPark", timeout=T), timeout=15, what="parked")
    st = sim.model.state()
    assert abs(st["mech"] - 360.0) < 0.01 and abs(st["wrap_min"] - 180.0) < 1e-9
    assert "/mount/set_axis0_wrap_range_min?degs=180.0" in sim.model.commands
    # Back to 100: nearest legal is mechanical 100 (no wrap change needed? 100 < 180).
    await tel.call("Unpark", timeout=T)
    await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=15, what="slew")
    assert abs(sim.model.state()["mech"] - 100.0) < 0.01
    await tel.aclose()


async def test_goto_refused_when_pwi4_reports_no_wrap_range(make):
    sim, server = make("pwi4", **WRAP)
    sim.model.report_wrap = False
    tel = await device(server)
    with pytest.raises(InvalidOperationException, match="wrap range"):
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    with pytest.raises(InvalidOperationException, match="wrap range"):
        await tel.call("Park", timeout=T)
    assert not any("goto" in c for c in sim.model.commands)
    await tel.aclose()


async def test_park_the_long_way_into_an_obstruction_is_stopped(make):
    """No wrap configured: PWI4 goes the long way and the axis stops short
    (here at mechanical 17.3); robofast stops it and the park fails."""
    sim, server = make(
        "pwi4",
        sim_kw={"az": 281.0, "alt": 46.0, "az_mech_min": 17.3, "slew_rate": 30.0},
        park_az=0.0,
        stall_time=0.5,
    )
    tel = await device(server)
    await tel.call("Park", timeout=T)
    with pytest.raises(Exception, match="no progress"):
        await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=20, what="park")
    # The stop reaches the simulator just after robofast reports the stall.
    for _ in range(50):
        if not sim.model.state()["slewing"]:
            break
        await asyncio.sleep(0.1)
    st = sim.model.state()
    assert not st["slewing"] and abs(st["mech"] - 17.3) < 0.01
    assert not await tel.get("AtPark", timeout=T)
    await tel.aclose()


async def test_park_timeout(make):
    sim, server = make("pwi4", sim_kw={"slew_rate": 1.0, "az": 100.0}, park_timeout=1.0)
    tel = await device(server)
    await tel.call("Park", timeout=T)
    await asyncio.sleep(1.6)
    with pytest.raises(Exception, match="park_timeout"):
        await tel.get("Slewing", timeout=T)
    assert not sim.model.state()["slewing"]
    await tel.aclose()


async def test_axis_disabled_during_a_slew_fails_it(make):
    sim, server = make("pwi4", sim_kw={"slew_rate": 2.0})
    tel = await device(server)
    await tel.put("SlewToAltAzAsync", Altitude=60.0, Azimuth=120.0, timeout=T)
    await asyncio.sleep(0.3)
    with sim.model.lock:
        sim.model.enabled[0] = False  # PWI disables azimuth (a drive fault)
    with pytest.raises(Exception, match="disabled the azimuth axis"):
        await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=5, what="slew")
    with pytest.raises(InvalidOperationException, match="azimuth axis motor is disabled"):
        await tel.put("SlewToAltAzAsync", Altitude=40.0, Azimuth=100.0, timeout=T)
    assert await tel.get("Connected", timeout=T)
    await tel.aclose()


async def test_watch_stops_azimuth_leaving_the_wrap_range(make):
    sim, server = make("pwi4", sim_kw={"slew_rate": 5.0, "az": 0.0}, **WRAP)
    with sim.model.lock:
        sim.model.mech = -80.0
        sim.model.goto_altaz(30.0, 0.0)
        sim.model.mech_target = -200.0  # something else drives it out
    await until(lambda: _async(server.mount.watch_stops >= 1), timeout=8, what="watch stop")
    await until(lambda: _async(not sim.model.state()["slewing"]), timeout=3, what="stopped")
    assert sim.model.state()["mech"] > -91.0


def test_wrap_config_checks():
    with pytest.raises(ValueError, match="go together"):
        config(1, "pwi4", az_wrap_min=-90.0)
    with pytest.raises(ValueError, match="pwi4 backend"):
        config(1, "pwi2", **WRAP)
    with pytest.raises(ValueError, match="at least 360"):
        config(1, "pwi4", az_wrap_min=0.0, az_wrap_max=300.0)


async def test_jog_refuses_a_long_way_round():
    sim = PWISim("pwi4", ready=True, homed=True, report_homed=True, alt=30.0, az=0.0).start()
    with sim.model.lock:
        sim.model.mech = 360.0  # parked through 360; PWI4's wrap still 0..360
    jog, _, _ = jog_for(sim, "pwi4", **WRAP)
    try:
        with pytest.raises(JogRefused, match="the long way"):
            await jog.altaz(0.5, 0.0)
        assert sim.model.commands == []
        with sim.model.lock:
            sim.model.wrap_min = 180.0
        assert await jog.altaz(0.5, 0.0)
        assert abs(sim.model.state()["mech"] - 360.0) < 0.01
    finally:
        await jog.pwi.aclose()
        sim.stop()


async def test_targets_do_not_carry_over_to_a_new_session(make):
    _, server = make("pwi4")
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    lst = await tel.get("SiderealTime", timeout=T)
    await tel.call("SlewToCoordinatesAsync", (lst - 1.0) % 24, 20.0, timeout=T)
    assert await tel.get("TargetDeclination", timeout=T) == 20.0
    await tel.set("Connected", False, timeout=T)
    await tel.aclose()
    tel2 = await device(server)  # a new session (e.g. ConformU)
    with pytest.raises(InvalidOperationException, match="not been set"):
        await tel2.get("TargetRightAscension", timeout=T)
    await tel2.call("AbortSlew", timeout=T)
    await tel2.aclose()


def _mntswver(driver_info: str, age: float = 0.0):
    """``DriverInfo`` through the imaging pipeline's telescope read
    (:data:`robofast.imaging.TELESCOPE_MEMBERS`) into a light frame's header:
    (value, comment) of ``MNTSWVER``."""
    from datetime import UTC, datetime, timedelta

    from robofast.fits_writer import FrameInfo, build_header
    from robofast.imaging import TELESCOPE_MEMBERS
    from robofast.registry import ValueRegistry

    now = datetime(2026, 11, 23, 6, 0, tzinfo=UTC)
    name, kw, unit, comment = TELESCOPE_MEMBERS["DriverInfo"]
    r = ValueRegistry()
    r.publish(
        f"t1.{name}",
        driver_info,
        max_age=60.0,  # ImagingConfig.pointing_max_age
        measured=now - timedelta(seconds=age),
        unit=unit,
        keyword=kw,
        comment=comment,
    )
    info = FrameInfo(
        telescope="t1",
        object="HD 1",
        obs_name="HD 1 [c1#0]",
        imagetyp="LIGHT",
        light=True,
        exptime_requested=1.0,
        host_start=now,
        index=0,
        start=r.snapshot(["t1"], now=now),
    )
    h, _ = build_header(info, (4, 4))
    return h["MNTSWVER"], h.comments["MNTSWVER"]


@pytest.mark.parametrize("backend", BACKENDS)
async def test_driver_info_carries_the_pwi_version_into_fits_headers(make, backend):
    """The live PWI version reaches each light frame's header as MNTSWVER
    (docs/data.md); PWI2, which reports none, says so; a stale read is
    written undefined like any other registry value."""
    from astropy.io import fits

    _, server = make(backend, sim_kw={"version": "4.1.6.0"})
    tel = await device(server)
    info = await tel.get("DriverInfo", timeout=T)
    await tel.aclose()
    if backend == "pwi4":
        assert info.startswith("PlaneWave PWI4 4.1.6.0;") and "pwi_server" in info
    else:
        assert info.startswith("PlaneWave PWI2 (reports no version);"), info
        assert "4.1.6" not in info
    value, _ = _mntswver(info)
    assert value == info
    value, comment = _mntswver(info, age=600.0)
    assert value is None or isinstance(value, fits.card.Undefined)
    assert comment.startswith("STALE") and "PlaneWave" in comment


@pytest.mark.parametrize("backend", BACKENDS)
async def test_regression_20261124_stop_leaves_no_task_pending(make, backend):
    """PR #173's CI: a server stopped mid-park left its park finisher pending
    on a stopped loop; the garbage collector destroyed it during a later test
    and asyncio logged an ERROR there. stop() now cancels and finishes the
    loop's background tasks first."""
    _sim, server = make(backend, sim_kw={"slew_rate": 0.2, "alt": 30.0, "az": 200.0})
    tel = await device(server)
    try:
        await tel.call("Park", timeout=T)
        assert server.mount.park_state == "parking"
    finally:
        await tel.aclose()
    server.stop()
    pending = [t for t in asyncio.all_tasks(server._loop) if not t.done()]

    assert not pending, pending


def test_ota_status_reads_temperatures_and_fans_and_drops_no_sensor():
    """The OTA snapshot the KiwiSpec header takes (M1TEMPn..., OTAFANn):
    PWI's -99 "no sensor" and a missing field are None, never a number."""
    from robofast.devices.pwi_server import ota_status

    got = ota_status(
        {
            "temperature.primary": "12.5",
            "temperature.secondary": "-99",
            "temperature.ambient": "nan",
            "temperature.backplate": "11.0",
            "fans.on": "True",
        }
    )
    assert got == {
        "m1_temp": 12.5,
        "m2_temp": None,
        "m3_temp": None,
        "ambient_temp": None,
        "backplate_temp": 11.0,
        "fans_on": True,
    }
    assert ota_status({})["fans_on"] is None


# -- PWI's own clock (pwi_clock_tolerance) ---------------------------------------------------

#: 2**32 ms in days: how far behind MINERVA T1's PWI2 clock ran (night 2026-12-14/15).
TICK_WRAP_DAYS = 2**32 / 86_400_000.0


def _radec_gotos(sim) -> list[str]:
    """The RA/Dec gotos PWI received (PWI2 ``move`` with ``ra2000``; PWI4
    ``goto_ra_dec_j2000``)."""
    return [c for c in sim.model.commands if "ra2000=" in c or "goto_ra_dec" in c]


def _true_target() -> tuple[float, float]:
    """An RA/Dec 1 h west of the meridian by the true (host) clock, at Dec 20."""
    from robofast.devices.tcsgo_sim import lst_hours

    return (lst_hours(SIM_LONGITUDE) - 1.0) % 24, 20.0


def _clock_errors(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "ERROR" and "PWI's clock is wrong" in r.getMessage()
    ]


def test_julian_date_is_parsed_from_both_backends():
    from robofast.devices.pwi_sim import CDK700Model, pwi4_status

    m = CDK700Model()
    now = time.time() / 86400.0 + 2440587.5
    for st in (parse_pwi4_status(pwi4_status(m)), parse_pwi2_status(pwi2_status(m))):
        assert st.julian_date == pytest.approx(now, abs=1e-4)
        assert st.lst_hours is not None
    m.clock_offset_days = -TICK_WRAP_DAYS
    st = parse_pwi2_status(pwi2_status(m))
    assert st.julian_date == pytest.approx(now - TICK_WRAP_DAYS, abs=1e-4)
    # No Julian date reported: None, never a made-up one.
    text = pwi2_status(m)
    start, end = text.index("<jd>"), text.index("</jd>") + len("</jd>")
    assert parse_pwi2_status(text[:start] + text[end:]).julian_date is None
    lines = [x for x in pwi4_status(m).split("\n") if not x.startswith("mount.julian_date=")]
    assert parse_pwi4_status("\n".join(lines)).julian_date is None


def test_clock_fault_message_and_tolerance_config():
    from robofast.devices.pwi_server import clock_fault

    # The night's own numbers: PWI2 JD 2461339.88, the true JD 2461389.59.
    why = clock_fault(2461339.88, 2461389.59, 60.0)
    assert why is not None
    assert "JD 2461339.88000" in why and "JD 2461389.59000" in why
    assert "-49.7100 d" in why and "behind" in why and "2**32 ms" in why
    assert "+3.69 h" in why  # the LST error: +3h41m
    assert clock_fault(2461389.59 + 30 / 86400, 2461389.59, 60.0) is None
    assert "2**32" not in (clock_fault(2461389.59 + 1.0, 2461389.59, 60.0) or "2**32")
    with pytest.raises(ValueError, match="pwi_clock_tolerance"):
        config(1, "pwi2", pwi_clock_tolerance=0)
    assert config(1, "pwi2").pwi_clock_tolerance == 60.0
    assert config(1, "pwi2", pwi_clock_tolerance=None).pwi_clock_tolerance is None


async def test_regression_20261215_a_pwi2_clock_2_32_ms_behind_refuses_radec_slews(make, caplog):
    """MINERVA T1, night 2026-12-14/15: PWI2's own status reported JD
    2461339.88 while the true JD was 2461389.59 -- exactly 2**32 ms
    (49.7103 d) behind, a 32-bit millisecond counter wrapping inside PWI2 --
    while the Windows clock was right. PWI2's LST was 3h41m off, and an
    RA/Dec goto put the mount at alt 24 az 276 instead of on its target. A
    PWI2 restart fixed it. The server now compares PWI's Julian date with
    its own clock, logs the fault once, reports it in Status and refuses
    RA/Dec slews instead of sending them."""
    caplog.set_level("INFO", logger="robofast.devices.pwi_server")
    sim, server = make("pwi2")
    sim.model.clock_offset_days = -TICK_WRAP_DAYS
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    ra, dec = _true_target()
    with pytest.raises(InvalidOperationException, match="PWI's clock is wrong") as exc:
        await tel.call("SlewToCoordinatesAsync", ra, dec, timeout=T)
    assert "2**32 ms" in str(exc.value) and "behind" in str(exc.value)
    await tel.set("TargetRightAscension", ra, timeout=T)
    await tel.set("TargetDeclination", dec, timeout=T)
    with pytest.raises(InvalidOperationException, match="PWI's clock is wrong"):
        await tel.put("SlewToTargetAsync", timeout=T)
    assert _radec_gotos(sim) == []
    status = json.loads(await tel.call("Action", "Status", "", timeout=T))
    assert "PWI's clock is wrong" in status["clock_error"]
    assert status["clock_offset_s"] == pytest.approx(-(2**32) / 1000.0, abs=5.0)
    assert status["pwi"]["julian_date"] == pytest.approx(
        time.time() / 86400.0 + 2440587.5 - TICK_WRAP_DAYS, abs=1e-3
    )
    # Logged once, not on every read (the limit watch reads every 0.1 s).
    await asyncio.sleep(1.0)
    assert len(_clock_errors(caplog)) == 1
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_pwi_clock_right_allows_radec_slews(make, caplog, backend):
    caplog.set_level("INFO", logger="robofast.devices.pwi_server")
    sim, server = make(backend)
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    await tel.call("SlewToCoordinatesAsync", *_true_target(), timeout=T)
    assert len(_radec_gotos(sim)) == 1
    await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=30, what="slew end")
    status = json.loads(await tel.call("Action", "Status", "", timeout=T))
    assert status["clock_error"] is None
    assert abs(status["clock_offset_s"]) < 5.0
    assert _clock_errors(caplog) == []
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_pwi_clock_fault_clears_once_the_clock_is_right(make, caplog, backend):
    caplog.set_level("INFO", logger="robofast.devices.pwi_server")
    sim, server = make(backend)
    sim.model.clock_offset_days = -TICK_WRAP_DAYS
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    with pytest.raises(InvalidOperationException, match="PWI's clock is wrong"):
        await tel.call("SlewToCoordinatesAsync", *_true_target(), timeout=T)
    sim.model.clock_offset_days = 0.0  # PWI restarted (its clock right again)

    async def cleared() -> bool:
        st = json.loads(await tel.call("Action", "Status", "", timeout=T))
        return st["clock_error"] is None

    await until(cleared, what="clock fault cleared")
    await tel.call("SlewToCoordinatesAsync", *_true_target(), timeout=T)
    assert len(_radec_gotos(sim)) == 1
    msgs = [r.getMessage() for r in caplog.records]
    assert sum("PWI's clock is right again" in m for m in msgs) == 1
    assert len(_clock_errors(caplog)) == 1
    await tel.aclose()


async def test_pwi_status_without_a_julian_date_raises_no_clock_fault(make, caplog):
    """A PWI whose status carries no Julian date: nothing to compare, no
    false alarm (PWI's clock wrong or not)."""
    caplog.set_level("INFO", logger="robofast.devices.pwi_server")
    sim, server = make("pwi2")
    mount = server.mount
    real = mount.pwi.status

    async def status():
        st = await real()
        raw = {k: v for k, v in st.raw.items() if k != "status.jd"}
        return dataclasses.replace(st, julian_date=None, raw=raw)

    mount.pwi.status = status
    sim.model.clock_offset_days = -TICK_WRAP_DAYS
    tel = await device(server)
    await tel.set("Tracking", True, timeout=T)
    lst = await tel.get("SiderealTime", timeout=T)  # PWI's own (wrong) LST
    await tel.call("SlewToCoordinatesAsync", (lst - 1.0) % 24, 20.0, timeout=T)
    assert len(_radec_gotos(sim)) == 1
    status_ = json.loads(await tel.call("Action", "Status", "", timeout=T))
    assert status_["clock_error"] is None
    assert _clock_errors(caplog) == []
    await tel.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_park_and_altaz_slews_work_under_a_pwi_clock_fault(make, backend):
    """Park is how the mount is made safe: a clock fault refuses RA/Dec
    slews only."""
    sim, server = make(backend)
    sim.model.clock_offset_days = -TICK_WRAP_DAYS
    tel = await device(server)
    await tel.put("SlewToAltAzAsync", Altitude=50.0, Azimuth=150.0, timeout=T)
    await until(lambda: _not(tel.get("Slewing", timeout=T)), timeout=30, what="alt/az slew")
    assert abs(await tel.get("Altitude", timeout=T) - 50.0) < 0.1
    await tel.call("Park", timeout=T)
    await until(lambda: tel.get("AtPark", timeout=T), timeout=30, what="parked")
    status = json.loads(await tel.call("Action", "Status", "", timeout=T))
    assert "PWI's clock is wrong" in status["clock_error"]
    assert _radec_gotos(sim) == []
    await tel.aclose()
