"""The spectrograph's session board (robofast.spectrum_sessions), on a fake
clock: no I/O."""

from __future__ import annotations

import json

import pytest

from robofast.spectrum_sessions import SessionBusy, SessionClosed, SpectrumSessions


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def board(clock):
    return SpectrumSessions(clock=clock, feeder_stale=30.0, heartbeat_stale=120.0)


INFO = {"request_id": "r1", "object": "HD 1", "target": {"ra": 1.0}, "exptime": 600, "feed": ["T1"]}


def test_open_view_and_info(board, clock):
    assert board.view() == {"session": None, "heartbeats": {}}
    board.heartbeat("aqawan1", "leader", ["T1", "T2"])
    s = board.open("aqawan1", INFO, join_until=clock.t + 300)
    assert len(s["id"]) == 12 and s["state"] == "forming" and s["client"] == "aqawan1"
    assert s["object"] == "HD 1" and s["feed"] == ["T1"] and s["target"] == {"ra": 1.0}
    assert s["join_until"] == clock.t + 300 and s["outcome"] is None
    v = board.view()
    assert v["session"]["id"] == s["id"]
    assert v["heartbeats"] == {"aqawan1": {"role": "leader", "working": ["T1", "T2"], "age": 0.0}}
    json.dumps(v)


def test_busy_and_replace(board, clock):
    a = board.open("aqawan1", INFO, clock.t + 300)
    with pytest.raises(SessionBusy) as exc:
        board.open("aqawan2", INFO, clock.t + 300)
    assert exc.value.session["id"] == a["id"]
    b = board.open("aqawan1", {**INFO, "request_id": "r2"}, clock.t + 300)
    assert b["id"] != a["id"] and board.view()["session"]["request_id"] == "r2"
    with pytest.raises(SessionClosed):
        board.feed(a["id"], "T4", "aqawan2", "ready")
    board.end(b["id"], "done")
    board.end(b["id"], "again")  # idempotent
    assert board.view()["session"]["outcome"] == "done"
    assert board.open("aqawan2", INFO, clock.t + 300)["client"] == "aqawan2"


def test_feed_states_and_staleness(board, clock):
    s = board.open("aqawan1", INFO, clock.t + 300)
    with pytest.raises(KeyError):
        board.feed("nope", "T4", "aqawan2", "ready")
    with pytest.raises(ValueError):
        board.feed(s["id"], "T4", "aqawan2", "guiding")
    v = board.feed(s["id"], "T4", "aqawan2", "announced")
    assert v["fresh_announced"] == ["T4"] and v["fresh_ready"] == []
    clock.t += 10
    v = board.feed(s["id"], "T4", "aqawan2", "ready", header={"alt": 50.0}, targets={"ra": 1.0})
    assert v["fresh_ready"] == ["T4"]
    f = v["feeders"]["T4"]
    assert f == {"client": "aqawan2", "state": "ready", "age": 0.0, "why": None}
    clock.t += 31
    v = board.view()["session"]
    assert v["fresh_ready"] == [] and v["feeders"]["T4"]["age"] == 31.0
    clock.t += 1  # the leader heartbeats; still forming
    board.feed(s["id"], "T4", "aqawan2", "dropped", why="no star")
    v = board.view()["session"]
    assert v["feeders"]["T4"]["state"] == "dropped" and v["feeders"]["T4"]["why"] == "no star"
    assert v["fresh_ready"] == [] and v["fresh_announced"] == []


def test_for_expose_returns_fresh_ready_and_closes(board, clock):
    s = board.open("aqawan1", INFO, clock.t + 300)
    board.feed(s["id"], "T4", "aqawan2", "ready", header={"alt": 50.0}, targets={"ra": 1.0})
    board.feed(s["id"], "T3", "aqawan2", "ready")
    clock.t += 25
    board.feed(s["id"], "T3", "aqawan2", "ready")
    clock.t += 10  # T4 is now stale
    got = board.for_expose(s["id"])
    assert got == [{"telescope": "T3", "client": "aqawan2", "header": None, "targets": None}]
    assert board.view()["session"]["state"] == "exposing"
    with pytest.raises(SessionClosed):
        board.feed(s["id"], "T4", "aqawan2", "ready")
    board.feed(s["id"], "T4", "aqawan2", "left")  # always accepted
    with pytest.raises(SessionBusy):  # exposing is live
        board.open("aqawan2", INFO, clock.t + 300)
    board.end(s["id"], "done")
    with pytest.raises(SessionClosed):
        board.for_expose(s["id"])
    with pytest.raises(KeyError):
        board.for_expose("nope")
    with pytest.raises(KeyError):
        board.end("nope", "x")


def test_owner_lost(board, clock):
    board.heartbeat("aqawan1", "leader", ["T1"])
    s = board.open("aqawan1", INFO, clock.t + 300)
    clock.t += 100
    board.heartbeat("aqawan1", "leader", ["T1"])
    clock.t += 100
    # Feeds from others do not keep the owner's session alive.
    board.feed(s["id"], "T4", "aqawan2", "announced")
    assert board.view()["session"]["state"] == "forming"
    clock.t += 21
    v = board.view()["session"]
    assert v["state"] == "ended" and v["outcome"] == "owner_lost"
    with pytest.raises(SessionClosed):
        board.feed(s["id"], "T4", "aqawan2", "ready")
    assert board.open("aqawan2", INFO, clock.t + 300)["client"] == "aqawan2"


def test_owner_lost_while_exposing(board, clock):
    s = board.open("aqawan1", INFO, clock.t + 300)
    board.for_expose(s["id"])
    clock.t += 121
    with pytest.raises(SessionClosed):
        board.for_expose(s["id"])
    assert board.view()["session"]["outcome"] == "owner_lost"
