"""Spectra shared across enclosures in the sequencer (docs/kiwispec.md,
"Shared sessions"): two enclosures' sequencers on one spectrograph session
board, Aqawan 1 leading (T1, T2), Aqawan 2 (T4) joining its exposure.

MINERVA n20261218: T4 planned its own spectra and waited 200 min on target
in the spectrograph's queue behind Aqawan 1's (median 26 min a spectrum).
JDE 2026-12-19: every spectroscopic telescope observes the same star in the
same exposure; one that cannot join sits out, never competing."""

from __future__ import annotations

import asyncio
import time

import pytest

from robofast.devices.kiwispec_client import KiwiSpecBusy, KiwiSpecError
from robofast.plan import Idle, Observation, StaticPlan
from robofast.spectrum_sessions import SessionBusy, SessionClosed, SpectrumSessions
from tests.core.test_rv_spectra import SEQ, TARGET, FakeGuider, FakeSpectrograph, spectrum_target

pytestmark = pytest.mark.virtual_time

SHARED = {**SEQ, "shared_spectra_poll": 0.05, "spectrum_partner_wait": 20.0}


class BoardSpectrograph(FakeSpectrograph):
    """The spectrograph and its session board, in memory (the service's
    /session endpoints and /expose's merge, as kiwispec_service does them)."""

    def __init__(self, timeline) -> None:
        super().__init__(timeline)
        self.board = SpectrumSessions(clock=time.monotonic)
        self.merged: list[list[str]] = []

    def client(self, name: str) -> BoardClient:
        return BoardClient(self, name)


class BoardClient:
    """One sequencer's KiwiSpecRemote on the shared spectrograph."""

    def __init__(self, spec: BoardSpectrograph, client: str) -> None:
        self.spec, self.client = spec, client

    def __getattr__(self, name):
        return getattr(self.spec, name)

    async def heartbeat(self, role, working):
        self.spec.board.heartbeat(self.client, role, working)
        return self.spec.board.view()

    async def open_session(self, info, join_until):
        try:
            return self.spec.board.open(self.client, info, join_until)
        except SessionBusy as exc:
            raise KiwiSpecBusy(f"409 busy: {exc}") from exc

    async def session_feed(self, sid, telescope, state, header=None, targets=None, why=None):
        try:
            return self.spec.board.feed(
                sid, telescope, self.client, state, header=header, targets=targets, why=why
            )
        except SessionClosed as exc:
            raise KiwiSpecError(f"409 closed: {exc}") from exc

    async def end_session(self, sid, outcome):
        self.spec.board.end(sid, outcome)
        return self.spec.board.view()

    async def session_view(self):
        return self.spec.board.view()

    async def expose(self, session=None, **frame):
        if session is not None:
            remote = self.spec.board.for_expose(session)
            frame["telescopes"] = list(frame["telescopes"]) + [r["telescope"] for r in remote]
            for r in remote:
                frame.setdefault("header", {}).setdefault("telescopes", {})[r["telescope"]] = r[
                    "header"
                ]
            self.spec.merged.append(frame["telescopes"])
        job = await self.spec.expose(**frame)
        self.spec.jobs[job["id"]]["client"] = self.client
        return {**job, "client": self.client}


class FollowPlan:
    """Aqawan 2's plan as the dispatcher answers a follower: join each
    forming session of the lead enclosure once, else wait with the
    enclosure open."""

    def __init__(self, me: str, joins: int = 1) -> None:
        self.me, self.joins = me, joins
        self.view: dict | None = None
        self.joined: set[str] = set()
        self.history: list = []

    def set_site_session(self, client, role, view, hold_open=1200.0):
        self.view = view

    def _answer(self, telescope, record):
        if len(self.history) >= self.joins:
            return None
        s = (self.view or {}).get("session") or {}
        if (
            s.get("state") == "forming"
            and s.get("client") != self.me
            and s["id"] not in self.joined
        ):
            if record:
                self.joined.add(s["id"])
            t = spectrum_target(name="rv1")
            t["spectrum"] = {
                "id": s["id"],
                "session": s["id"],
                "leader": s["client"],
                "remote": True,
                "feed": [telescope],
                "target": TARGET,
            }
            return Observation.from_dict(t)
        return Idle(0.05, "waiting for the next shared spectrum", True)

    async def next_observation(self, telescope):
        return self._answer(telescope, True)

    async def peek(self, telescope):
        return self._answer(telescope, False)

    def report(self, telescope, obs, outcome, frames, files=None):
        self.history.append((telescope, obs.name, outcome, frames))

    def unsupported(self, telescope, obs, reason):
        pass


def two_enclosures(make_rig, tmp_path, *, t4_delay=0.0):
    spec = None
    a1 = make_rig(
        telescopes=2,
        plan=StaticPlan([spectrum_target(exptime=2.0)], ["t1", "t2"]),
        seq={**SHARED, "shared_spectra": "lead"},
    )
    spec = BoardSpectrograph(a1.timeline)
    a1.sequencer.spectrograph = spec.client("aqawan1")
    a1.sequencer.spectrograph_names = {"t1": "T1", "t2": "T2"}
    a2 = make_rig(
        telescopes=1, plan=FollowPlan("aqawan2"), seq={**SHARED, "shared_spectra": "follow"}
    )
    a2.sequencer.spectrograph = spec.client("aqawan2")
    a2.sequencer.spectrograph_names = {"t1": "T4"}
    for rig, names in ((a1, ("t1", "t2")), (a2, ("t1",))):
        for n in names:
            g = FakeGuider(rig.timeline, n)
            rig.sequencer.units[n].guider = g
    a2.sequencer.units["t1"].guider.start_delay = t4_delay
    return spec, a1, a2


async def test_regression_20261218_t4_joins_aqawan1s_spectrum_instead_of_queueing(
    make_rig, tmp_path
):
    spec, a1, a2 = two_enclosures(make_rig, tmp_path, t4_delay=1.0)
    await a2.start()
    await a1.start()
    await a1.until_over(60)
    # One exposure, fed by all three telescopes: T4 was waited for.
    [frame] = spec.science()
    assert sorted(frame["telescopes"]) == ["T1", "T2", "T4"]
    assert [sorted(m) for m in spec.merged] == [["T1", "T2", "T4"]]
    assert "T4" in frame["header"]["telescopes"]
    # T4 never asked the spectrograph for an exposure of its own.
    assert len(spec.science()) == 1
    joined = a2.timeline.events("spectrum_joined", "seq")
    assert joined and joined[0].detail.get("remote") is True
    # The board session ended with the spectrum, saying it was taken, and
    # T4's plan was told so (n20261219: it counts there too).
    await asyncio.sleep(0.5)
    ended = spec.board.view()["session"]
    assert (ended["state"], ended["outcome"]) == ("ended", "complete")
    assert [h[2] for h in a2.sequencer.plan.history] == ["complete"]
    # Aqawan 2 never released its enclosure for being idle while waiting.
    assert not a2.timeline.events("idle_release", "seq")
    await a2.stop()


async def test_a_follower_restarting_does_not_abort_the_leaders_shared_spectrum(make_rig, tmp_path):
    spec, a1, a2 = two_enclosures(make_rig, tmp_path)
    await a2.start()
    await a1.start()
    from robofast.testing.checks import wait_until

    await wait_until(lambda: any(j["state"] == "running" for j in spec.jobs.values()), 30)
    from robofast.sequencer import CleanupReport

    report = CleanupReport(0, ["t1"])
    await a2.sequencer._startup_spectrograph(report)
    assert not [c for c in spec.calls if c[0] == "abort"]
    await a1.until_over(60)
    await a2.stop()


async def test_without_a_follower_the_leader_exposes_alone(make_rig, tmp_path):
    a1 = make_rig(
        telescopes=2,
        plan=StaticPlan([spectrum_target(exptime=1.0)], ["t1", "t2"]),
        seq={**SHARED, "shared_spectra": "lead"},
    )
    spec = BoardSpectrograph(a1.timeline)
    a1.sequencer.spectrograph = spec.client("aqawan1")
    for n in ("t1", "t2"):
        a1.sequencer.units[n].guider = FakeGuider(a1.timeline, n)
    await a1.start()
    await a1.until_over(60)
    [frame] = spec.science()
    assert sorted(frame["telescopes"]) == ["t1", "t2"]


async def test_a_slow_follower_stays_announced_longer_than_the_board_keeps_a_quiet_feeder(
    make_rig, tmp_path
):
    """The leader waits for a joiner still preparing (spectrum_partner_wait),
    even past the board's feeder_stale (30 s): the joiner keeps its
    announcement fresh while it slews, focuses and acquires."""
    spec, a1, a2 = two_enclosures(make_rig, tmp_path, t4_delay=45.0)
    for rig in (a1, a2):
        rig.sequencer.config.spectrum_partner_wait = 120.0
    await a2.start()
    await a1.start()
    await a1.until_over(300)
    [frame] = spec.science()
    assert sorted(frame["telescopes"]) == ["T1", "T2", "T4"]
    await a2.stop()


async def test_regression_20261219_a_joiner_is_told_when_the_leaders_frame_was_not_taken(
    make_rig, tmp_path
):
    """The leader's exposure fails: its board session ends "failed" and the
    joiner reports interrupted, so its plan does not count the spectrum."""
    spec, a1, a2 = two_enclosures(make_rig, tmp_path)
    spec.fail_next = "readout failed"
    await a2.start()
    await a1.start()
    await a1.until_over(60)
    await asyncio.sleep(0.5)
    ended = spec.board.view()["session"]
    assert ended["outcome"] == "failed"
    assert [h[2] for h in a2.sequencer.plan.history] == ["interrupted"]
    assert a2.timeline.events("spectrum_remote_lost", "seq")
    await a2.stop()
