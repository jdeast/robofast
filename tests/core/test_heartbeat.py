"""The enclosure heartbeat: supervisor side, fake hardware, OmniSim watchdog."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from robofast import DeviceOwner, SafetyConfig, SafetySupervisor, Timeline
from robofast.heartbeat_watchdog import HeartbeatWatchdog
from robofast.testing.alpaca_server import FakeAlpacaServer
from robofast.testing.checks import wait_until
from robofast.testing.fakes import FakeDeviceError, FakeDome

HEARTBEAT = dict(heartbeat_interval=0.05, heartbeat_timeout=0.4, heartbeat_max_loop_age=0.3)


async def test_healthy_supervisor_keeps_the_enclosure_open(make_rig):
    # Looser than HEARTBEAT: a healthy loop on 4 slow, busy cores (the fast
    # tier runs -n 2) once went past 0.3 s and tripped the 0.4 s watchdog.
    slack = dict(heartbeat_interval=0.1, heartbeat_timeout=1.0, heartbeat_max_loop_age=0.75)
    rig = make_rig(safety=slack, heartbeat_timeout=1.0)
    await rig.start()
    await wait_until(rig.exposing, 5)
    await asyncio.sleep(2.5)  # well past the heartbeat timeout
    alarms = [a for a in rig.supervisor.alarms if "heartbeat" in a]
    assert rig.dome_open() and rig.dome.watchdog_trips == 0, alarms
    assert rig.supervisor.status()["pinged_ago"] < 0.5


async def test_stuck_enclosure_loop_withholds_the_heartbeat(make_rig, monkeypatch):
    """The process is alive and its event loop runs, but the enforcement loop
    is stuck: the pings stop, and the hardware closes on its own."""
    rig = make_rig(safety=HEARTBEAT, heartbeat_timeout=0.4)
    await rig.start()
    await wait_until(rig.exposing, 5)

    async def stuck() -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(rig.supervisor, "_enforce_once", stuck)
    t0 = time.monotonic()
    dt = await wait_until(rig.dome_closed, 2, what="hardware close")
    assert rig.dome.watchdog_trips == 1
    assert any("heartbeat withheld" in a for a in rig.supervisor.alarms)
    # loop age + device timeout + travel (+ one in-flight pass and slack)
    assert dt < 0.3 + 0.4 + 0.2 + 0.4
    print(f"stuck enclosure loop: hardware closed {time.monotonic() - t0:.2f} s later")


async def test_regression_20261211_the_heartbeat_goes_on_while_the_close_waits_for_the_park(
    make_rig,
):
    # onsky 2026-12-11: at each lease release the routine close waited
    # (~36 s) for the telescopes to park; the enclosure loop counted as
    # stuck after heartbeat_max_loop_age and the pings stopped, so the
    # hardware's own timer could close the roof on telescopes still
    # parking. The wait is bounded (park_wait): the heartbeat goes on.
    cfg = dict(HEARTBEAT, park_before_close=True, park_wait=4.0)
    rig = make_rig(telescopes=2, safety=cfg, heartbeat_timeout=0.4)
    await rig.start(sequencer=False)
    lease = await asyncio.wait_for(rig.supervisor.request_open("x"), 5)
    await asyncio.wait_for(lease.wait_open(), 5)
    for tel in rig.tels:
        tel.Unpark()
        tel._park_time = 1.2  # parks slower than the loop-age limit (0.3 s) + timeout
    lease.release()
    await wait_until(rig.dome_closed, 6, what="closed after the park")
    assert rig.parked()
    assert rig.dome.watchdog_trips == 0  # the supervisor closed it, not the timer
    assert not any("heartbeat withheld" in a for a in rig.supervisor.alarms)


def test_fake_dome_refuses_to_open_without_heartbeat():
    dome = FakeDome(travel=0.0, heartbeat_timeout=0.05)
    time.sleep(0.1)
    with pytest.raises(FakeDeviceError, match="heartbeat"):
        dome.OpenShutter()
    dome.Action("Heartbeat")
    dome.OpenShutter()
    assert dome.state() == 0
    time.sleep(0.1)
    assert dome.state() == 1 and dome.watchdog_trips == 1


def test_heartbeat_interval_needs_a_heartbeat_device():
    tl = Timeline()
    owner = DeviceOwner("x", lambda: None, tl)
    with pytest.raises(ValueError, match="heartbeat"):
        SafetySupervisor(
            "s",
            dome=owner,
            safety_monitor=owner,
            timeline=tl,
            config=SafetyConfig(heartbeat_interval=1.0, heartbeat_timeout=60.0),
        )


def test_heartbeat_interval_is_checked_against_the_device_timeout():
    """At least four pings per device timeout (legacy: "ensure 4 heartbeats
    before timeout"); a config that cannot be checked is rejected too."""
    assert SafetyConfig(heartbeat_interval=15, heartbeat_timeout=60).heartbeat_interval == 15
    assert SafetyConfig().heartbeat_interval is None  # no heartbeat device: fine
    with pytest.raises(ValueError, match="needs heartbeat_timeout"):
        SafetyConfig(heartbeat_interval=10)
    with pytest.raises(ValueError, match="4 pings"):
        SafetyConfig(heartbeat_interval=16, heartbeat_timeout=60)
    with pytest.raises(ValueError, match="> 0"):
        SafetyConfig(heartbeat_interval=0, heartbeat_timeout=60)


async def test_watchdog_closes_a_dome_without_a_heartbeat():
    """The OmniSim stand-in: pings keep it quiet; when they stop, it closes."""
    dome = FakeDome(travel=0.1)  # no heartbeat of its own (like OmniSim)
    server = FakeAlpacaServer({"dome": dome}).start()
    wd = HeartbeatWatchdog(server.address, timeout=0.3, check_interval=0.05).start()
    url = f"http://{wd.address}/api/v1/dome/0/action"
    try:
        async with httpx.AsyncClient(trust_env=False) as http:

            async def ping() -> None:
                r = await http.put(url, data={"Action": "Heartbeat", "Parameters": ""})
                assert r.json()["ErrorNumber"] == 0

            await ping()
            dome.OpenShutter()
            for _ in range(10):  # 0.5 s of pings: stays open
                await ping()
                await asyncio.sleep(0.05)
            assert dome.state() == 0 and wd.trips == 0
            t0 = time.monotonic()
            await wait_until(lambda: dome.state() == 1, 2, what="watchdog close")
            assert wd.trips == 1 and wd.closes_sent == 1
            assert time.monotonic() - t0 < 0.3 + 0.05 + 0.1 + 0.3
    finally:
        wd.stop()
        server.stop()


async def test_supervisor_stops_and_closes_when_its_loops_lose_their_cancels(make_rig):
    """A cancel landing inside an httpx request can be lost (the request
    returns normally; robofast.cancel). Every supervisor loop loses one
    here. Stopping must still end within its bound, stop the heartbeat pings
    (they would keep the hardware from closing by itself), send the final
    close, and pass the stopper's cancellation on."""
    rig = make_rig(safety=HEARTBEAT, heartbeat_timeout=0.4)
    sup = rig.supervisor
    await rig.start(sequencer=False)
    await wait_until(lambda: sup.status()["pinged_ago"] is not None, 5)
    pings = 0
    lost: set[str] = set()

    async def lose_cancel_once(what: str) -> None:
        try:
            await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            if what in lost:
                raise
            lost.add(what)  # lost, as inside httpx: the "request" just returns

    async def ping(*_a, **_k):
        nonlocal pings
        pings += 1
        await lose_cancel_once("heartbeat")

    async def read_weather():
        await lose_cancel_once("weather")
        return True, "safe", True

    async def enforce():
        await lose_cancel_once("enclosure")

    sup._hb.call = ping
    sup._read_weather = read_weather
    sup._enforce_once = enforce
    await asyncio.sleep(0.1)  # every loop is inside its "request"
    run = rig.tasks[0]
    n0 = len(rig.timeline.entries())
    run.cancel()
    done, _ = await asyncio.wait({run}, timeout=sup.config.dome_timeout + 3)
    rig.tasks.remove(run)
    assert done, "the supervisor's stop hangs on loops whose cancels were lost"
    assert run.cancelled(), "the supervisor swallowed its own cancellation"
    assert lost == {"heartbeat", "weather", "enclosure"}
    assert any(e.what == "CloseShutter" for e in rig.timeline.entries()[n0:])
    n = pings
    await asyncio.sleep(0.5)
    assert pings == n, "heartbeat pings go on after the supervisor stopped"
    assert not sup.open_allowed()
