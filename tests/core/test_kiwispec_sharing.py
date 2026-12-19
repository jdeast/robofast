"""KiwiSpec service: sharing the one spectrograph (the claim queue), the
night label and clock, and the iodine stage's positions read from the live
server (docs/kiwispec.md). Against the spectrograph-PC simulator, on
loopback."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from robofast.clock import ScaledClock
from robofast.devices.kiwispec_client import KiwiSpecBusy
from robofast.devices.kiwispec_service import KiwiSpecRemote, KiwiSpecServer

from .test_kiwispec import http, run_job, service, service_config, sim  # noqa: F401


async def _status(c):
    return (await c.get("/status")).json()


async def test_a_second_client_waits_in_the_queue_then_gets_it(http, sim):  # noqa: F811
    r = await http.post("/expose", json={"kind": "dark", "exptime": 0.8, "client": "aqawan1"})
    assert r.status_code == 202
    first = r.json()["id"]
    t0 = time.monotonic()
    waiting = asyncio.create_task(
        http.post("/expose", json={"kind": "bias", "wait": 10, "client": "aqawan2"})
    )
    await asyncio.sleep(0.2)
    st = await _status(http)
    assert [q["client"] for q in st["queue"]] == ["aqawan2"]
    # Nobody jumps the queue: a request without a wait is refused at once.
    r = await http.post("/expose", json={"kind": "bias"})
    assert r.status_code == 409 and r.json()["busy"] is True
    r = await waiting
    assert r.status_code == 202, r.text
    assert r.json()["client"] == "aqawan2"
    assert time.monotonic() - t0 > 0.5  # it waited for the first job
    done = (await http.get(f"/jobs/{first}")).json()
    assert done["state"] == "done"
    job = (await http.get(f"/jobs/{r.json()['id']}", params={"wait": 10})).json()
    assert job["state"] == "done"
    assert (await _status(http))["queue"] == []


async def test_the_wait_is_bounded_and_answers_busy(sim):  # noqa: F811
    server = await KiwiSpecServer(service_config(sim, max_queue=1)).start(status_loop=False)
    try:
        a = KiwiSpecRemote(server.url, client="aqawan1")
        b = KiwiSpecRemote(server.url, client="aqawan2", queue_wait=0.3)
        await a.expose(kind="dark", exptime=1.5)
        t0 = time.monotonic()
        with pytest.raises(KiwiSpecBusy):
            await b.expose(kind="bias")
        assert 0.25 < time.monotonic() - t0 < 1.5
        # The queue is bounded: with one waiting, the next is refused at once.
        slow = asyncio.create_task(KiwiSpecRemote(server.url, queue_wait=5).expose(kind="bias"))
        # Wait until it is really queued (a fixed 0.1 s sleep flaked under load).
        async with httpx.AsyncClient(base_url=server.url, timeout=2) as c:
            for _ in range(100):
                if len((await c.get("/status")).json().get("queue", [])) == 1:
                    break
                await asyncio.sleep(0.02)
        # Refused at once, not after waiting: a long queue_wait makes the two
        # outcomes far apart, so load cannot blur them.
        patient = KiwiSpecRemote(server.url, client="aqawan2", queue_wait=5.0)
        t0 = time.monotonic()
        with pytest.raises(KiwiSpecBusy):
            await patient.expose(kind="bias")
        assert time.monotonic() - t0 < 2.0
        assert (await slow)["state"] in ("queued", "running")
        assert await a.abort("test")
    finally:
        await server.stop()


async def test_a_waiter_that_goes_away_does_not_keep_the_spectrograph(http, sim):  # noqa: F811
    r = await http.post("/expose", json={"kind": "dark", "exptime": 0.5})
    assert r.status_code == 202
    async with httpx.AsyncClient(base_url=str(http.base_url), timeout=0.2) as impatient:
        with pytest.raises(httpx.TimeoutException):
            await impatient.post("/expose", json={"kind": "bias", "wait": 30})
    job = (await http.get(f"/jobs/{r.json()['id']}", params={"wait": 10})).json()
    assert job["state"] == "done"
    # The abandoned request may have been handed the spectrograph and run
    # its bias; either way nothing is left holding it.
    st = await _status(http)
    for _ in range(50):
        st = await _status(http)
        if st["busy"] is None:
            break
        await asyncio.sleep(0.1)
    assert st["busy"] is None and st["queue"] == [], st


async def test_regression_20261211_a_waiter_that_hangs_up_leaves_the_queue(http, sim):  # noqa: F811
    # onsky 2026-12-11: a sequencer whose feed had dropped out left its
    # request queued behind the other enclosure's 1800 s spectrum, and the
    # job started (and was aborted) 22 min later. A client that hangs up
    # now takes its request out of the queue: no job ever starts for it.
    r = await http.post("/expose", json={"kind": "dark", "exptime": 0.8, "client": "aqawan2"})
    first = r.json()["id"]
    async with httpx.AsyncClient(base_url=str(http.base_url), timeout=10) as gone:
        waiting = asyncio.create_task(
            gone.post("/expose", json={"kind": "bias", "wait": 30, "client": "aqawan1"})
        )
        for _ in range(50):
            if (await _status(http))["queue"]:
                break
            await asyncio.sleep(0.02)
        assert [q["client"] for q in (await _status(http))["queue"]] == ["aqawan1"]
        waiting.cancel()  # the sequencer withdraws it
        await asyncio.gather(waiting, return_exceptions=True)
    for _ in range(50):
        if not (await _status(http))["queue"]:
            break
        await asyncio.sleep(0.02)
    assert (await _status(http))["queue"] == []  # out at once, the dark still running
    assert (await http.get(f"/jobs/{first}")).json()["state"] == "running"
    await http.get(f"/jobs/{first}", params={"wait": 10})
    await asyncio.sleep(0.3)
    st = await _status(http)
    assert st["busy"] is None, st  # nothing was handed the spectrograph
    assert (await http.get(f"/jobs/{first + 1}")).status_code == 404


async def test_the_sequencer_names_the_night(http, sim):  # noqa: F811
    job = await run_job(http, "/expose", {"kind": "bias", "night": "n20261109"})
    assert job["results"][0]["file"].startswith("n20261109.Bias.")
    job = await run_job(
        http, "/calibrate", {"frames": [{"kind": "bias", "n": 2}], "night": "n20261109"}
    )
    assert all(r["file"].startswith("n20261109.") for r in job["results"])
    r = await http.post("/expose", json={"kind": "bias", "night": "20261109"})
    assert r.status_code == 400


async def test_an_injected_clock_stamps_the_exposures(sim, tmp_path):  # noqa: F811
    from datetime import UTC, datetime

    path = tmp_path / "clock.json"
    ScaledClock(datetime(2026, 11, 10, 3, 0, tzinfo=UTC), 1.0).write(path)
    site = {"timezone": "America/Phoenix"}  # the site's night rule (robofast/clock.py)
    server = await KiwiSpecServer(service_config(sim, clock={"file": str(path)}, site=site)).start(
        status_loop=False
    )
    try:
        async with httpx.AsyncClient(base_url=server.url, timeout=10) as c:
            job = await run_job(c, "/expose", {"kind": "bias"})
        r = job["results"][0]
        assert r["start_utc"].startswith("2026-11-10T03:00")
        # No night given: the site's rule, the MST date of the evening (20:00
        # MST on the 9th), never the UT date (the 10th).
        assert r["file"].startswith("n20261109.")
    finally:
        await server.stop()


# -- the iodine stage's positions: the live server is authoritative ----------------------


async def test_stage_positions_are_learned_from_the_live_server(http, sim):  # noqa: F811
    r = await http.post("/configure", json={"iodine": "out"})
    assert r.status_code == 200, r.text
    assert r.json()["stage"] == {"mm": 102.0, "name": "out"}
    st = await _status(http)
    assert st["stage_positions_live"] == {"out": 102.0}
    assert not any("stage" in a for a in st["alarms"])


async def test_flipped_positions_follow_the_server_not_a_hard_coded_table(sim):  # noqa: F811
    # The stage's motor and sensor were swapped once, flipping the
    # positions: whatever the live server's ini says is where "in" is.
    sim.config.stage_positions = {"in": 145.0, "flat": 88.0, "out": 55.0}
    server = await KiwiSpecServer(
        service_config(sim, stage_positions={"in": 11.0, "out": 102.0}, stage_timeout=3.0)
    ).start(status_loop=False)
    try:
        async with httpx.AsyncClient(base_url=server.url, timeout=10) as c:
            r = await c.post("/configure", json={"iodine": "in"})
            assert r.status_code == 200, r.text
            assert r.json()["stage"] == {"mm": 145.0, "name": "in"}
            st = (await c.get("/status")).json()
        assert st["stage_positions_live"]["in"] == 145.0
        # The stale configured cross-check raises an alarm.
        assert any("authoritative" in a and "'in'" in a for a in st["alarms"]), st["alarms"]
    finally:
        await server.stop()


# -- shared sessions (robofast.spectrum_sessions) --------------------------------------


async def test_session_round_trip_and_busy(service):  # noqa: F811
    lead = KiwiSpecRemote(service.url, client="aqawan1")
    join = KiwiSpecRemote(service.url, client="aqawan2")
    board = await lead.heartbeat("leader", ["T1", "T2"])
    assert board["heartbeats"]["aqawan1"]["working"] == ["T1", "T2"]
    s = await lead.open_session({"request_id": "r1", "object": "HD1234"}, time.time() + 60)
    assert s["state"] == "forming" and s["object"] == "HD1234"
    with pytest.raises(KiwiSpecBusy):
        await join.open_session({"request_id": "r2"}, time.time() + 60)
    v = await join.session_feed(s["id"], "T4", "announced")
    assert v["fresh_announced"] == ["T4"]
    v = await join.session_feed(s["id"], "T4", "ready", header={"alt": 50.0}, targets={"ra": 10})
    assert v["fresh_ready"] == ["T4"] and v["feeders"]["T4"]["client"] == "aqawan2"
    assert (await join.session_view())["session"]["id"] == s["id"]
    st = await lead.status()
    assert st["session"]["session"]["fresh_ready"] == ["T4"]
    async with httpx.AsyncClient(base_url=service.url, timeout=5) as c:
        r = await c.post("/session/nope/feed", json={"telescope": "T4", "state": "ready"})
        assert r.status_code == 404
        r = await c.post(f"/session/{s['id']}/feed", json={"telescope": "T9", "state": "ready"})
        assert r.status_code == 400
    await lead.end_session(s["id"], "done")
    async with httpx.AsyncClient(base_url=service.url, timeout=5) as c:
        r = await c.post(
            f"/session/{s['id']}/feed",
            json={"client": "aqawan2", "telescope": "T4", "state": "ready"},
        )
        assert r.status_code == 409 and r.json()["closed"] is True
    assert (await join.session_view())["session"]["outcome"] == "done"


async def test_expose_with_a_session_feeds_the_remote_telescopes(service, sim):  # noqa: F811
    lead = KiwiSpecRemote(service.url, client="aqawan1")
    join = KiwiSpecRemote(service.url, client="aqawan2")
    s = await lead.open_session({"request_id": "r1", "object": "HD1234"}, time.time() + 60)
    await join.session_feed(
        s["id"],
        "T4",
        "ready",
        header={"alt": 50.0, "guide_state": "guiding"},
        targets={"ra": 10.5, "dec": -20.0},
    )
    job = await lead.expose(
        session=s["id"],
        kind="science",
        exptime=0.3,
        object="HD1234",
        telescopes=["T1"],
        targets={"T1": {"ra": 10.5, "dec": -20.0}},
    )
    assert job["remote_feed"] == [{"telescope": "T4", "client": "aqawan2"}]
    job = await lead.job(job["id"], wait=10)
    assert job["state"] == "done", job
    f = job["frames"][0]
    assert f["telescopes"] == ["T1", "T4"]
    assert f["header"]["T4"] == {"alt": 50.0, "guide_state": "guiding"}
    assert f["targets"]["T4"] == {"ra": 10.5, "dec": -20.0}
    r = job["results"][0]
    assert r["telescopes"] == ["T1", "T4"] and r["remote_feed"] == job["remote_feed"]
    assert r["targets"]["T4"]["ra"] == 10.5 and r["targets"]["T4"]["n"] == 4
    saved = sim.files[r["file"]]["header"]
    assert saved["FIBFEED"][0] == "T1,T4"
    assert saved["TARGRA4"][0] == pytest.approx(10.5)
    assert (await lead.session_view())["session"]["state"] == "exposing"
    with pytest.raises(Exception, match="409"):
        await join.session_feed(s["id"], "T4", "ready")
    await lead.end_session(s["id"], "done")


async def test_expose_with_an_unknown_session_still_exposes(service):  # noqa: F811
    lead = KiwiSpecRemote(service.url, client="aqawan1")
    job = await lead.expose(
        session="nope", kind="science", exptime=0.2, object="HD1234", telescopes=["T1"]
    )
    job = await lead.job(job["id"], wait=10)
    assert job["state"] == "done", job
    assert job["frames"][0]["telescopes"] == ["T1"] and job["remote_feed"] == []
