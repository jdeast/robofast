"""Spectra shared across enclosures, the dispatcher's part (docs/kiwispec.md,
"Shared sessions"; JDE 2026-12-19: every spectroscopic telescope observes
the same star in the same exposure, and a telescope that cannot join does
photometry or sits out, never competing for the spectrograph).

MINERVA n20261218: Aqawan 2's T4 planned its own spectra and waited 200 min
in the spectrograph's queue behind Aqawan 1's, ran out of its own targets
and closed its enclosure twice for being idle."""

from __future__ import annotations

from robofast.dispatch import SITE_STALE
from robofast.plan import Idle, Observation
from tests.core.test_dispatch import NIGHT, Clock, group, make, tlimits

SPEC = {"spectrograph": {"type": "kiwispec"}}


def rv(gid: str, ha: float = -1.0, dec: float = 20.0) -> dict:
    g = group(gid, ha=ha, dec=dec, instrument="spectrograph", exptime=600)
    g["requests"][0]["configurations"][0]["type"] = "SPECTRUM"
    return g


def follower(groups, clock=None):
    d = make(
        groups,
        clock=clock,
        limits={"t4": tlimits(instruments=["spectrograph"])},
        instruments=SPEC,
    )
    return d


def view(session=None, lead_age=5.0, working=("T1", "T2")):
    return {
        "session": session,
        "heartbeats": {
            "aqawan1-sequencer": {"role": "lead", "working": list(working), "age": lead_age},
            "aqawan2-sequencer": {"role": "follow", "working": [], "age": 1.0},
        },
    }


def forming(config_id="a-c", sid="s1", state="forming"):
    return {
        "id": sid,
        "client": "aqawan1-sequencer",
        "state": state,
        "config_id": config_id,
        "spectrum": f"{config_id}#0@x",
        "object": "a",
    }


def share(d, v, role="follow"):
    d.set_site_session(f"aqawan{'2' if role == 'follow' else '1'}-sequencer", role, v)


async def test_a_follower_never_leads_while_the_lead_enclosure_works():
    d = follower([rv("a")])
    share(d, view())
    ans = await d.next_observation("t4")
    assert isinstance(ans, Idle) and not ans.hold_open
    assert any("follows aqawan1-sequencer's spectra" in r for r in _reasons(d))


async def test_it_joins_the_lead_enclosures_forming_spectrum_once():
    d = follower([rv("a"), rv("b", ha=0.5)])
    share(d, view(forming("a-c")))
    obs = await d.next_observation("t4")
    assert isinstance(obs, Observation), obs
    assert obs.spectrum["remote"] is True
    assert obs.spectrum["id"] == obs.spectrum["session"] == "s1"
    assert obs.spectrum["leader"] == "aqawan1-sequencer"
    assert obs.object == "a"
    d.report("t4", obs, "complete", 0)
    # Not joined again; it waits for the next one with the enclosure open.
    again = await d.next_observation("t4")
    assert isinstance(again, Idle) and again.hold_open
    # The shared frame counts for the request here too.
    assert "a-r" in d.visits


async def test_regression_20261219_a_joined_spectrum_counts_for_the_joiners_request_once():
    """n20261219: T1 and T2 fed Aqawan 2's 30-min spectrum of HIP117712;
    Aqawan 1's plan did not count it and took HIP117712 again at once."""
    d = make(
        [rv("a"), rv("b", ha=0.5)],
        limits={t: tlimits(instruments=["spectrograph"]) for t in ("t1", "t2")},
        instruments=SPEC,
    )
    s = forming("a-c")
    s["client"] = "aqawan2-sequencer"
    share(d, view(s, working=()), role="lead")
    o1 = await d.next_observation("t1")
    o2 = await d.next_observation("t2")
    assert o1.spectrum["remote"] and o2.spectrum["remote"]
    d.report("t1", o1, "complete", 0)
    d.report("t2", o2, "complete", 0)
    assert [e["session"] for e in d.observed["a-c"]] == ["s1"]  # once, not per feeder
    assert len(d.visits["a-r"]) == 1
    share(d, view(None, working=()), role="lead")
    nxt = await d.next_observation("t1")
    assert isinstance(nxt, Observation) and nxt.object == "b"


async def test_a_joined_spectrum_that_was_not_taken_does_not_count():
    d = follower([rv("a")])
    share(d, view(forming("a-c")))
    obs = await d.next_observation("t4")
    d.report("t4", obs, "interrupted", 0)
    assert "a-c" not in d.observed and "a-r" not in d.visits
    share(d, view(None, working=()))
    again = await d.next_observation("t4")
    assert isinstance(again, Observation) and again.object == "a"


async def test_peek_offers_the_join_so_a_closed_follower_asks_for_a_lease():
    d = follower([rv("a")])
    share(d, view(forming("a-c")))
    assert isinstance(await d.peek("t4"), Observation)


async def test_a_target_below_the_followers_limits_is_refused():
    d = follower([rv("low", ha=7.0)])
    share(d, view(forming("low-c")))
    ans = await d.next_observation("t4")
    assert isinstance(ans, Idle)
    assert d._site_joined["t4"] == "s1"  # refused once, not asked again


async def test_an_exposing_session_is_not_joined_but_keeps_the_enclosure_open():
    d = follower([rv("a")])
    share(d, view(forming("a-c", state="exposing")))
    ans = await d.next_observation("t4")
    assert isinstance(ans, Idle) and ans.hold_open


async def test_a_follower_leads_when_the_lead_enclosure_is_not_working():
    for v in (view(working=()), view(lead_age=SITE_STALE + 1)):
        d = follower([rv("a")])
        share(d, v)
        obs = await d.next_observation("t4")
        assert isinstance(obs, Observation) and not obs.spectrum.get("remote"), v


async def test_an_unreadable_board_makes_a_follower_wait():
    d = follower([rv("a")])
    share(d, None)
    assert isinstance(await d.next_observation("t4"), Idle)


async def test_the_leader_does_not_start_one_over_another_enclosures_session():
    d = make([rv("a")], limits={"t1": tlimits(instruments=["spectrograph"])}, instruments=SPEC)
    s = forming("zzz-c", state="exposing")
    s["client"] = "aqawan2-sequencer"
    share(d, view(s), role="lead")
    ans = await d.next_observation("t1")
    assert isinstance(ans, Idle) and ans.hold_open
    share(d, view(None), role="lead")
    assert isinstance(await d.next_observation("t1"), Observation)


async def test_hold_open_lasts_only_a_while_after_the_last_shared_spectrum():
    clock = Clock(NIGHT)
    d = follower([rv("a")], clock=clock)
    share(d, view(forming("a-c", state="exposing")))
    share(d, view(None))  # it ended
    assert (await d.next_observation("t4")).hold_open
    clock.advance(d.site_hold_open + 1)
    share(d, view(None))
    assert not (await d.next_observation("t4")).hold_open


async def test_not_shared_is_unchanged():
    d = follower([rv("a")])
    assert isinstance(await d.next_observation("t4"), Observation)


def _reasons(d):
    return [r for c in d.evaluate("t4") for r in c.reasons]
