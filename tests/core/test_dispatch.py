"""The dispatch scheduler, with a fixed clock (no devices)."""

from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from robofast import sky
from robofast.clock import NightRule
from robofast.dispatch import (
    DispatchConfig,
    DispatchScheduler,
    TelescopeLimits,
    describe_score,
    dispatch_from_config,
)
from robofast.plan import Idle, Observation, plan_from_config
from robofast.request_model import RequestGroup, Status, load_request_groups


def tlimits(**kw):
    """TelescopeLimits with the test suite's generic values (no defaults in core)."""
    return TelescopeLimits(**{"instruments": ["imager"], "min_alt": 21.0, "max_alt": 83.0, **kw})


SITES = Path(__file__).resolve().parents[2] / "sites"
MINERVA = sky.Site(31.680407, -110.878977, 2316.0)
#: Midnight MST at Mt. Hopkins: the Sun is far down (about -77 deg).
NIGHT = datetime(2026, 11, 15, 7, 0, tzinfo=UTC)
sky.offline_iers()
LST = sky.sky_now(MINERVA, NIGHT).lst_hours


class Clock:
    def __init__(self, t: datetime = NIGHT) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


def ic(exptime: float = 60.0, count: int = 1, filter: str | None = None) -> dict:
    """An OCS instrument config."""
    d: dict = {"exposure_time": exptime, "exposure_count": count}
    if filter is not None:
        d["optical_elements"] = {"filter": filter}
    return d


#: Constraint names robofast keeps in the constraints' extra_params.
_EXTRA_CONSTRAINTS = {"min_alt", "max_alt", "max_sun_alt", "min_ha", "max_ha"}


def group(
    gid: str,
    ha: float = -1.0,
    dec: float = 20.0,
    *,
    priority: float = 1.0,
    instrument: str = "imager",
    exptime: float = 60.0,
    count: int = 1,
    ics: list | None = None,
    constraints: dict | None = None,
    too: dict | None = None,
    telescopes: list[str] | None = None,
    cadence: dict | None = None,
    max_attempts: int | None = None,
    **request,
) -> dict:
    """A one-configuration group in the OCS shape; ``ha`` is its hour angle
    at NIGHT. ``too`` (deadline, policy, class) makes it a RAPID_RESPONSE;
    the robofast-only keywords go into the right ``extra_params``."""
    config: dict = {
        "id": f"{gid}-c",
        "type": "EXPOSE",
        "instrument_type": instrument,
        "target": {"type": "ICRS", "name": gid, "ra": (LST - ha) % 24.0 * 15.0, "dec": dec},
        "instrument_configs": ics or [ic(exptime, count)],
    }
    if constraints:
        ocs = {k: v for k, v in constraints.items() if k not in _EXTRA_CONSTRAINTS}
        extra = {k: v for k, v in constraints.items() if k in _EXTRA_CONSTRAINTS}
        config["constraints"] = {**ocs, **({"extra_params": extra} if extra else {})}
    extra_r: dict = {}
    if telescopes is not None:
        extra_r["telescopes"] = telescopes
    if cadence is not None:
        extra_r["cadence"] = cadence
    if max_attempts is not None:
        extra_r["max_attempts"] = max_attempts
    r = {"id": f"{gid}-r", "configurations": [config], **request}
    if extra_r:
        r["extra_params"] = extra_r
    d = {"id": gid, "ipp_value": priority, "observation_type": "NORMAL", "requests": [r]}
    if too is not None:
        d["observation_type"] = "RAPID_RESPONSE"
        d["extra_params"] = {"too": too}
    return d


def alt_now(g: dict, when: datetime = NIGHT) -> float:
    t = g["requests"][0]["configurations"][0]["target"]
    return float(sky.altitudes(MINERVA, [t["ra"] / 15.0], [t["dec"]], [[when]])[0][0])


def make(groups, clock=None, limits=None, **kw) -> DispatchScheduler:
    limits = limits or {"t1": tlimits(), "t2": tlimits()}
    return DispatchScheduler(
        load_request_groups(groups), MINERVA, limits, clock=clock or Clock(), **kw
    )


def by_id(d: DispatchScheduler, telescope: str = "t1") -> dict:
    return {c.request.id: c for c in d.evaluate(telescope)}


async def run_visit(d: DispatchScheduler, telescope: str = "t1", outcome="complete"):
    obs = await d.next_observation(telescope)
    assert isinstance(obs, Observation), obs
    d.report(telescope, obs, outcome, obs.count if outcome == "complete" else 0)
    return obs


# -- scoring -----------------------------------------------------------------


ADD = DispatchConfig(score_mode="add")


async def test_score_is_priority_plus_bonuses():
    d = make([group("a", ha=-1, priority=2), group("b", ha=-1, priority=3)], config=ADD)
    cands = by_id(d)
    for c in cands.values():
        assert c.ok
        assert c.score == pytest.approx(sum(c.terms.values()))
        assert set(c.terms) == {"priority", "airmass", "setting"}
        assert 0 < c.terms["airmass"] <= 1 and 0 <= c.terms["setting"] <= 1
    assert cands["b-r"].score - cands["a-r"].score == pytest.approx(1.0)
    obs = await d.next_observation("t1")
    assert obs.name.startswith("b ") and obs.ra_hours == pytest.approx((LST + 1) % 24)


def test_setting_bonus_favours_a_target_about_to_be_lost():
    # Same priority: one near transit, one about to sink below 21 deg.
    d = make([group("rising", ha=-1.5), group("setting", ha=4.7)], config=ADD)
    assert 21 < alt_now(group("setting", ha=4.7)) < 35
    c = by_id(d)
    assert c["setting-r"].terms["setting"] > 0.5 > c["rising-r"].terms["setting"]
    # t_left: the analytic setting hour angle for 21 deg.
    h_set = sky.setting_hour_angle(MINERVA.latitude, 20.0, 21.0)
    t_left = (h_set - 4.7) * 3600 * sky.SIDEREAL
    assert c["setting-r"].terms["setting"] == pytest.approx(1 - t_left / 7200, abs=0.01)


def test_airmass_bonus_is_one_at_transit():
    groups = [group("transit", ha=0.0, dec=10.0), group("east", ha=-3.0, dec=10.0)]
    c = by_id(make(groups, config=ADD))
    assert c["transit-r"].terms["airmass"] == pytest.approx(1.0, abs=0.01)
    assert c["east-r"].terms["airmass"] < 0.9


def test_weights_are_tunable():
    d = make([group("a")], config=DispatchConfig(score_mode="add", w_airmass=0.0, w_setting=0.0))
    c = by_id(d)["a-r"]
    assert c.score == pytest.approx(1.0)


def test_cadence_bonus_grows_until_overdue():
    clock = Clock()
    d = make([group("a", cadence={"min_interval": 3600})], clock=clock)
    assert by_id(d)["a-r"].terms["cadence"] == 1.0  # never observed
    d.visits["a-r"] = [NIGHT - timedelta(seconds=5400)]
    assert by_id(d)["a-r"].terms["cadence"] == pytest.approx(0.5)


@pytest.mark.parametrize("mi", [600.0, 3600.0, 10800.0, 43200.0])
@pytest.mark.parametrize("over", [0.0, 0.1, 0.5, 0.9, 1.0, 2.0])
def test_a_short_cadence_ramps_over_min_interval_as_before(mi, over):
    """min_interval <= cadence_ramp (2-3 h program stars): the term is
    exactly the formula before 2026-12-16."""
    clock = Clock()
    d = make([group("a", cadence={"min_interval": mi})], clock=clock)
    since = mi * (1.0 + over)
    d.visits["a-r"] = [NIGHT - timedelta(seconds=since)]
    assert by_id(d)["a-r"].terms["cadence"] == pytest.approx(min(1.0, max(0.0, (since - mi) / mi)))


def test_a_long_cadence_ramps_over_cadence_ramp():
    mi = 14 * 86400.0
    d = make([group("a", cadence={"min_interval": mi})])
    for after, want in ((3600.0, 1 / 12), (21600.0, 0.5), (43200.0, 1.0), (86400.0, 1.0)):
        d.visits["a-r"] = [NIGHT - timedelta(seconds=mi + after)]
        assert by_id(d)["a-r"].terms["cadence"] == pytest.approx(want)
    d.config = DispatchConfig(cadence_ramp=None)  # before 2026-12-16
    d.visits["a-r"] = [NIGHT - timedelta(seconds=mi + 21600.0)]
    assert by_id(d)["a-r"].terms["cadence"] == pytest.approx(21600.0 / mi)
    with pytest.raises(ValueError, match="cadence_ramp"):
        DispatchConfig(cadence_ramp=0.0)


async def _revisit_days(cadence_ramp: float | None) -> float:
    """Nights at the same sidereal time (the same placements every night),
    one visit a night: a 14-day standard at transit against three
    short-cadence program stars of the same priority, each at full cadence
    weight. The days between the standard's first two visits."""
    clock = Clock()
    groups = [
        group("std", ha=0.0, cadence={"min_interval": 14 * 86400.0, "max_per_night": 1}),
        *(group(f"p{i}", ha=-0.5, cadence={"min_interval": 7200.0}) for i in range(3)),
    ]
    d = make(
        groups, clock=clock, config=DispatchConfig(cadence_ramp=cadence_ramp, min_moon_sep=0.0)
    )
    for night in range(40):
        clock.t = NIGHT + timedelta(seconds=night * 86400.0 * sky.SIDEREAL)
        await run_visit(d)
        seen = d.visits.get("std-r", [])
        if len(seen) == 2:
            return (seen[1] - seen[0]).total_seconds() / 86400.0
    raise AssertionError(f"the standard was seen {len(seen)} times in 40 nights")


async def test_regression_20261216_a_long_min_interval_is_honoured():
    """A scheduler replay (2026-12-16) of the RV standards: with the cadence
    term ramping over a whole min_interval after the request came due, a
    just-due standard lost to short-cadence stars already at full weight,
    and an 11.6-day setting was realised as 16-21 days. Now the term is
    full half a day after the request is due."""
    assert 14.0 <= await _revisit_days(43200.0) <= 15.0
    assert await _revisit_days(None) > 21.0  # the old ramp


# -- score_mode "multiply" (the default; JDE 2026-12-15) ---------------------


def _airmass(g: dict) -> float:
    return sky.airmass(alt_now(g))


def test_regression_20261215_a_low_priority_well_placed_target_beats_a_high_priority_poorly_placed_one():  # noqa: E501 (the name is the regression)
    # 12-10..13: priority was added to time terms each <= 1, so the 36
    # priority-3 rows beat every TOI (<= 1.17) wherever they were: 0 TOIs
    # in 4 nights. Multiplied, a priority-1 TOI near transit at airmass
    # ~1.1 beats a priority-3 star low in the east at airmass ~2.
    toi, star = group("toi", ha=-0.3, dec=20.0, priority=1.0), group("star", ha=-4.4, priority=3.0)
    assert _airmass(toi) < 1.15 and 1.9 < _airmass(star) < 2.1
    c = by_id(make([toi, star]))
    assert c["toi-r"].score > c["star-r"].score
    assert c["toi-r"].terms["placement"] > 0.9 > 0.35 > c["star-r"].terms["placement"]
    # The old additive score chose the star.
    c = by_id(make([toi, star], config=ADD))
    assert c["star-r"].score > c["toi-r"].score


async def test_multiply_score_is_priority_times_f():
    clock = Clock()
    d = make(
        [group("a", ha=-1, priority=2, cadence={"min_interval": 3600}), group("cal", ha=-1)],
        clock=clock,
        config=DispatchConfig(airmass_power=3.0, w_setting=0.5),
    )
    d.visits["a-r"] = [NIGHT - timedelta(seconds=5400)]
    a = by_id(d)["a-r"]
    t = a.terms
    assert set(t) == {"priority", "placement", "setting", "cadence", "f"}
    assert t["cadence"] == pytest.approx(0.5) and 0 <= t["setting"] <= 0.5
    assert t["f"] == pytest.approx(t["placement"] * (1 + t["setting"] + t["cadence"]))
    assert a.score == pytest.approx(2 * t["f"])
    # placement is the add mode's airmass ratio to airmass_power.
    ratio = by_id(make([group("a", ha=-1)], config=ADD))["a-r"].terms["airmass"]
    assert t["placement"] == pytest.approx(ratio**3)
    # The decision log line shows the product.
    text = describe_score(a.score, t)
    assert text.startswith(f"score {a.score:.3f} = priority 2.000 x f {t['f']:.3f}; f = placement")
    assert "(1 + setting" in text and "+ cadence 0.500)" in text


def test_multiply_not_observable_or_not_due_scores_zero():
    clock = Clock()
    groups = [
        group("down", ha=7.0, priority=5),  # below the horizon
        group("due", ha=-1, cadence={"min_interval": 3600}),
        group("notdue", ha=-1, priority=5, cadence={"min_interval": 3600}),
    ]
    d = make(groups, clock=clock)
    d.visits["notdue-r"] = [NIGHT - timedelta(seconds=600)]
    c = by_id(d)
    assert not c["down-r"].ok and c["down-r"].score == 0.0
    assert not c["notdue-r"].ok and c["notdue-r"].score == 0.0
    assert c["due-r"].ok and c["due-r"].score > 0
    # Add mode keeps them at -inf, as before.
    d = make(groups, clock=clock, config=ADD)
    d.visits["notdue-r"] = [NIGHT - timedelta(seconds=600)]
    assert by_id(d)["notdue-r"].score == -math.inf


def test_multiply_priority_decides_between_equally_placed_targets():
    c = by_id(make([group(g, ha=-1, priority=p) for g, p in (("a", 1), ("b", 3), ("c", 1.2))]))
    assert c["b-r"].score > c["c-r"].score > c["a-r"].score
    assert c["b-r"].score == pytest.approx(3 * c["a-r"].score)
    assert c["b-r"].terms["f"] == pytest.approx(c["a-r"].terms["f"])


def test_multiply_setting_urgency_raises_f():
    # Airmass ~2, one rising, one setting (a little lower, so placed a
    # little worse): the setting one, about to be lost, has the higher f.
    rising, setting = group("rising", ha=-4.4), group("setting", ha=4.55)
    assert 1.9 < _airmass(rising) < _airmass(setting) < 2.1
    c = by_id(make([rising, setting]))
    assert c["setting-r"].terms["placement"] < c["rising-r"].terms["placement"]
    assert c["setting-r"].terms["setting"] > 0 == c["rising-r"].terms["setting"]
    assert c["setting-r"].terms["f"] > c["rising-r"].terms["f"]


def test_add_mode_reproduces_the_old_scores_exactly():
    # The old formula, written out: priority + w_airmass * min(1, X_best /
    # X_now) + w_setting * max(0, 1 - t_left / horizon) + w_cadence * overdue.
    cfg = DispatchConfig(score_mode="add", w_airmass=0.7, w_setting=1.3, w_cadence=0.9)
    clock = Clock()
    groups = [
        group("a", ha=-2.0, dec=5.0, priority=3, cadence={"min_interval": 3600}),
        group("b", ha=4.5, dec=30.0, priority=1.17),
    ]
    d = make(groups, clock=clock, config=cfg)
    d.visits["a-r"] = [NIGHT - timedelta(seconds=4500)]
    c = by_id(d)
    for g, gid in zip(groups, ("a-r", "b-r"), strict=True):
        t = g["requests"][0]["configurations"][0]["target"]
        x_best = sky.airmass(sky.transit_altitude(MINERVA.latitude, t["dec"]))
        ha = sky.hour_angle(sky.sky_now(MINERVA, NIGHT).lst_hours, t["ra"] / 15.0)
        h_set = min(sky.setting_hour_angle(MINERVA.latitude, t["dec"], 21.0), 12.0)
        t_left = (h_set - ha) * 3600.0 * sky.SIDEREAL
        old = (
            g["ipp_value"]
            + 0.7 * min(1.0, x_best / _airmass(g))
            + 1.3 * max(0.0, 1.0 - t_left / 7200.0)
        )
        if gid == "a-r":
            old += 0.9 * 0.25  # (4500 - 3600) / 3600
        assert c[gid].score == pytest.approx(old, rel=1e-9)
        assert c[gid].score == sum(c[gid].terms.values())
    assert set(c["a-r"].terms) == {"priority", "airmass", "setting", "cadence"}


@pytest.mark.parametrize("mode", ["multiply", "add"])
async def test_regression_20261215_a_seeded_hour_observes_the_toi_at_transit_only_when_multiplied(
    mode,
):
    # An hour of 15-min spectra: four priority-3 stars rising in the east
    # (airmass ~2, once a night each) and a priority-1 TOI at transit whose
    # window closes after the hour. Multiplied, the TOI goes first, at
    # airmass ~1; added, the stars fill the hour and the TOI is lost.
    clock = Clock()
    end = (NIGHT + timedelta(hours=1)).isoformat()
    once = {"min_interval": 0, "max_per_night": 1}
    groups = [group(f"star{i}", ha=-4.6 - 0.1 * i, priority=3, cadence=once) for i in range(4)]
    groups.append(
        group(
            "toi",
            ha=0.0,
            priority=1,
            cadence=once,
            windows=[{"start": NIGHT.isoformat(), "end": end}],
        )
    )
    d = make(groups, clock=clock, config=DispatchConfig(score_mode=mode))
    names: list[str] = []
    while clock.t < NIGHT + timedelta(hours=1):
        obs = await d.next_observation("t1")
        if not isinstance(obs, Observation):
            break
        names.append(obs.name.split()[0])
        clock.advance(900)
        d.report("t1", obs, "complete", obs.count)
    if mode == "multiply":
        assert names[0] == "toi"
    else:
        assert "toi" not in names and len(names) == 4


def test_score_mode_is_checked():
    with pytest.raises(ValueError, match="score_mode"):
        DispatchConfig(score_mode="product")
    with pytest.raises(ValueError, match="airmass_power"):
        DispatchConfig(airmass_power=-1.0)


def test_ties_are_broken_by_id():
    d = make([group("b"), group("a")])  # same place, same priority
    a, b = d.evaluate("t1")[::-1]
    assert a.score == b.score
    for _ in range(3):
        assert d._best("t1", NIGHT, sky.sky_now(MINERVA, NIGHT))[0].request.id == "a-r"


# -- hard constraints -----------------------------------------------------------


def _reasons(d, rid, telescope="t1"):
    c = by_id(d, telescope)[rid]
    assert not c.ok
    return " | ".join(c.reasons)


def test_altitude_limits_per_telescope():
    g = group("low", ha=4.9)
    assert 21 < alt_now(g) < 30
    d = make(
        [g, group("zenith", ha=0.0, dec=31.7)],
        limits={"t1": tlimits(min_alt=21), "t2": tlimits(min_alt=30)},
    )
    assert by_id(d, "t1")["low-r"].ok
    assert "outside [30, 83]" in _reasons(d, "low-r", "t2")
    assert "outside [21, 83]" in _reasons(d, "zenith-r")  # MAXALT: too close to the zenith


def test_altitude_checked_over_the_whole_visit():
    # Up now, but below 21 deg before a long visit ends.
    g = group("sinking", ha=5.0, exptime=3600)
    assert alt_now(g) > 21
    assert "altitude" in _reasons(make([g]), "sinking-r")


def test_constraints_only_tighten():
    d = make(
        [
            group("strict", ha=-3, constraints={"min_alt": 60}),
            group("loose", ha=5.6, constraints={"min_alt": 5}),
            group("airmass", ha=-3, constraints={"max_airmass": 1.1}),
        ]
    )
    assert 5 < alt_now(group("loose", ha=5.6)) < 21
    assert "outside [60, 83]" in _reasons(d, "strict-r")
    assert "outside [21, 83]" in _reasons(d, "loose-r")  # cannot loosen the telescope's
    assert "altitude" in _reasons(d, "airmass-r")


def test_hour_angle_limits():
    d = make(
        [group("west", ha=2.5), group("east", ha=-2.5)],
        limits={"t1": tlimits(min_ha=-2.0, max_ha=2.0), "t2": tlimits()},
    )
    assert "hour angle" in _reasons(d, "west-r") and "hour angle" in _reasons(d, "east-r")
    assert by_id(d, "t2")["west-r"].ok


def test_azimuth_window_per_telescope():
    """A telescope's azimuth window (``min_az``/``max_az``): a target outside
    it is not for that telescope, but still for one without the window (the
    hardware rehearsal's --az-window; a mount the guard would refuse)."""
    east, west = group("east", ha=-2.5, dec=10.0), group("west", ha=2.5, dec=10.0)
    d = make(
        [east, west],
        limits={"t1": tlimits(min_az=180.0, max_az=300.0), "t2": tlimits()},
    )
    assert "azimuth" in _reasons(d, "east-r") and "outside [180, 300]" in _reasons(d, "east-r")
    assert by_id(d, "t1")["west-r"].ok
    assert by_id(d, "t2")["east-r"].ok and by_id(d, "t2")["west-r"].ok
    # Over the whole visit: a target about to leave the window is not taken.
    leaving = group("leaving", ha=-0.2, dec=10.0, exptime=3600)  # south: az ~ 175 -> ~ 220
    d = make([leaving], limits={"t1": tlimits(min_az=150.0, max_az=190.0), "t2": tlimits()})
    assert "azimuth" in _reasons(d, "leaving-r")
    # A window through north (min_az > max_az).
    north = group("north", ha=0.0, dec=70.0)
    d = make([north, east], limits={"t1": tlimits(min_az=300.0, max_az=60.0), "t2": tlimits()})
    assert by_id(d, "t1")["north-r"].ok
    assert "azimuth" in _reasons(d, "east-r")
    with pytest.raises(ValueError, match="min_az"):
        TelescopeLimits.from_dict(
            {"instruments": ["imager"], "min_alt": 21, "max_alt": 83, "min_az": 10, "max_az": 10},
            "t1",
        )


async def test_azimuth_window_sends_a_spectrum_to_the_telescope_that_can_point():
    """With the next observation, not just ``evaluate``: t1 (window west)
    gets the western target although the eastern one ranks higher; t2 (no
    window) gets the eastern one. (Spectra: test_rv_spectra.py.)"""
    east, west = group("east", ha=-2.5, dec=10.0, priority=5), group("west", ha=2.5, dec=10.0)
    d = make([east, west], limits={"t1": tlimits(min_az=180.0, max_az=300.0), "t2": tlimits()})
    obs = await d.next_observation("t1")
    assert isinstance(obs, Observation) and obs.name.startswith("west"), obs
    obs2 = await d.next_observation("t2")
    assert isinstance(obs2, Observation) and obs2.name.startswith("east"), obs2


def test_moon_separation():
    moon = sky.sky_now(MINERVA, NIGHT).moon  # topocentric (GCRS) place
    g = group("near-moon")
    g["requests"][0]["configurations"][0]["target"].update(
        ra=float(moon.ra.deg), dec=float(moon.dec.deg) + 3.0
    )
    assert "from the Moon (limit 10)" in _reasons(make([g]), "near-moon-r")
    # A configuration may ask for more separation, never less.
    far = group("far", constraints={"min_lunar_distance": 179})
    assert "from the Moon (limit 179)" in _reasons(make([far]), "far-r")


async def test_sun_limit_and_the_night_ending():
    # Late afternoon (Sun setting) at Mt. Hopkins: idle, not done.
    clock = Clock(datetime(2026, 11, 15, 0, 0, tzinfo=UTC))
    d = make([group("a")], clock=clock)
    assert "Sun at" in _reasons(d, "a-r")
    assert isinstance(await d.next_observation("t1"), Idle)
    # Dawn (Sun rising past -12): the night is over.
    clock.t = datetime(2026, 11, 15, 13, 30, tzinfo=UTC)
    assert sky.sky_now(MINERVA, clock.t).sun_alt > -12
    assert await d.next_observation("t1") is None


def test_time_windows():
    start = NIGHT - timedelta(hours=1)
    d = make(
        [
            group("in", windows=[{"start": start.isoformat(), "end": "2026-11-16T00:00:00Z"}]),
            group(
                "short",
                exptime=600,
                windows=[
                    {"start": start.isoformat(), "end": (NIGHT + timedelta(minutes=5)).isoformat()}
                ],
            ),
            group(
                "later", windows=[{"start": "2026-11-16T00:00:00Z", "end": "2026-11-17T00:00:00Z"}]
            ),
        ]
    )
    assert by_id(d)["in-r"].ok
    assert "outside its windows" in _reasons(d, "short-r")  # the visit would not fit
    assert "outside its windows" in _reasons(d, "later-r")


def test_window_end_counts_as_setting():
    end = NIGHT + timedelta(minutes=30)
    d = make(
        [group("a", ha=-1, windows=[{"start": "2026-11-14T00:00:00Z", "end": end.isoformat()}])]
    )
    assert by_id(d)["a-r"].terms["setting"] == pytest.approx(1 - 1800 / 7200)


def test_instrument_and_telescope_compatibility():
    d = make(
        [group("spec", instrument="spectrograph"), group("t2only", telescopes=["t2"])],
        limits={
            "t1": tlimits(instruments=["imager"]),
            "t2": tlimits(instruments=["imager", "spectrograph"]),
        },
        instruments={"spectrograph": {"type": "camera_spectrograph"}},
    )
    assert "t1 has no spectrograph" in _reasons(d, "spec-r")
    assert "not for t1" in _reasons(d, "t2only-r")
    assert by_id(d, "t2")["spec-r"].ok and by_id(d, "t2")["t2only-r"].ok
    with pytest.raises(ValueError, match="unknown telescopes"):
        make([group("x", telescopes=["t9"])])


def test_instrument_types_decide_what_an_instrument_takes():
    """An instrument's type (its dispatch config declaration) says which
    configuration types and instrument parameters it takes; with no
    instrument_type, whichever of the telescope's instruments takes it."""
    spectrum = group("rv", instrument="spectrograph")
    sc = spectrum["requests"][0]["configurations"][0]
    sc["type"] = "SPECTRUM"
    sc["instrument_configs"] = [{"exposure_time": 60, "extra_params": {"iodine": True}}]
    dark = group("dark", instrument="spectrograph")
    dark["requests"][0]["configurations"][0]["type"] = "DARK"
    anyinst = group("any")
    del anyinst["requests"][0]["configurations"][0]["instrument_type"]
    limits = {
        "t1": tlimits(instruments=["imager", "spectrograph"]),
        "t2": tlimits(instruments=["imager"]),
    }
    d = make(
        [spectrum, dark, anyinst], limits=limits, instruments={"spectrograph": {"type": "kiwispec"}}
    )
    assert d.instrument_types["spectrograph"].name == "kiwispec"
    assert d.instrument_types["imager"].name == "imager"
    assert by_id(d, "t1")["rv-r"].ok
    assert "t2 has no spectrograph" in _reasons(d, "rv-r", "t2")
    # KiwiSpec takes SPECTRUM only (before, any type named any instrument).
    assert "t1's spectrograph (kiwispec) takes no DARK" in _reasons(d, "dark-r")
    assert by_id(d, "t1")["any-r"].ok and by_id(d, "t2")["any-r"].ok
    obs = d._make_observation(d._new_visit(d.requests["rv-r"], NIGHT, 0.0))
    assert obs.spectrum["params"] == {"iodine": "in"}  # as KiwiSpec takes it
    # An imager does not take KiwiSpec's parameters.
    d = make([spectrum], limits=limits, instruments={"spectrograph": {"type": "imager"}})
    assert "t1's spectrograph (imager) takes no SPECTRUM" in _reasons(d, "rv-r")
    assert "takes no extra_params ['iodine']" in _reasons(d, "rv-r")
    with pytest.raises(ValueError, match="instrument 'spectrograph' has no type"):
        make([], limits=limits)
    with pytest.raises(ValueError, match="instrument type 'nope' is not one of"):
        make([], limits=limits, instruments={"spectrograph": {"type": "nope"}})


async def test_cadence_and_nightly_max():
    clock = Clock()
    d = make([group("a", cadence={"min_interval": 3600, "max_per_night": 2})], clock=clock)
    await run_visit(d)
    assert d.visits_tonight("a-r") == 1
    assert d.status("a-c") is Status.PENDING  # standing: back to pending
    clock.advance(1800)
    assert "too soon" in _reasons(d, "a-r")
    assert isinstance(await d.next_observation("t1"), Idle)
    clock.advance(1800)
    await run_visit(d)
    clock.advance(3600)
    assert "2 visits tonight" in _reasons(d, "a-r")
    # The next night (after local noon) counts afresh.
    clock.t = NIGHT + timedelta(days=1)
    assert by_id(d)["a-r"].ok


async def test_a_cadence_pool_shares_the_nightly_maximum():
    # One B star a night, whichever: max_per_night counts the whole pool.
    pooled = {"min_interval": 0, "max_per_night": 1, "pool": "bstars"}
    clock = Clock()
    d = make(
        [
            group("b1", cadence=pooled, priority=2.0),
            group("b2", cadence=pooled),
            group("rv", cadence={"min_interval": 0, "max_per_night": 1}),
        ],
        clock=clock,
    )
    assert by_id(d)["b2-r"].ok
    await run_visit(d)  # b1, the higher priority
    assert d.visits_tonight("b1-r") == 1 and d.pool_visits_tonight("bstars") == 1
    assert "1 visits of pool 'bstars' tonight" in _reasons(d, "b2-r")
    assert by_id(d)["rv-r"].ok  # not in the pool
    clock.t = NIGHT + timedelta(days=1)
    assert by_id(d)["b2-r"].ok and d.pool_visits_tonight("bstars") == 0
    with pytest.raises(ValueError, match="pool shares max_per_night"):
        make([group("x", cadence={"pool": "bstars"})])


async def test_a_soft_pool_limit_demotes_instead_of_refusing():
    # MINERVA's B stars: past the night's one, another is taken only when
    # nothing else is observable (better than idling; legacy divided its
    # weight by 1e6), never ahead of any eligible request.
    soft = {"min_interval": 0, "max_per_night": 1, "pool": "bstars", "limit": "soft"}
    clock = Clock()
    d = make(
        [
            group("b1", cadence=soft, priority=5.0),
            group("b2", cadence=soft, priority=5.0),
            group("rv", cadence={"min_interval": 3600, "max_per_night": 2}, priority=0.1),
        ],
        clock=clock,
        limits={"t1": tlimits()},
    )
    assert not by_id(d)["b2-r"].demoted
    obs = await run_visit(d)  # b1: highest priority, nothing demoted yet
    assert obs.name.startswith("b1")
    b2 = by_id(d)["b2-r"]
    assert b2.ok and b2.demoted == "cadence: 1 visits of pool 'bstars' tonight already"
    assert not b2.reasons
    # Any other eligible request wins, however low its priority.
    obs = await run_visit(d)
    assert obs.name.startswith("rv")
    # Now rv is too soon, so the only observable request is a demoted B
    # star: it is taken rather than idle, and the record says why.
    assert "too soon" in _reasons(d, "rv-r")
    obs = await run_visit(d)
    assert obs.name.startswith("b")
    assert d.pool_visits_tonight("bstars") == 2
    clock.t = NIGHT + timedelta(days=1)
    assert not by_id(d)["b2-r"].demoted  # a new night counts afresh


async def test_a_soft_limit_never_beats_an_eligible_request():
    soft = {"min_interval": 0, "max_per_night": 1, "pool": "bstars", "limit": "soft"}
    clock = Clock()
    d = make(
        [
            group("b1", cadence=soft, priority=100.0),
            group("b2", cadence=soft, priority=100.0),
            group("img", priority=0.01),
        ],
        clock=clock,
        limits={"t1": tlimits()},
    )
    assert (await run_visit(d)).name.startswith("b1")
    # img (priority 0.01) beats b2 (priority 100, demoted), on every
    # telescope that can take it.
    cands = by_id(d)
    assert cands["b2-r"].score > cands["img-r"].score and cands["b2-r"].demoted
    assert (await run_visit(d)).name.startswith("img")
    # Per-request (no pool) soft limits work the same way.
    d = make(
        [group("a", cadence={"min_interval": 0, "max_per_night": 1, "limit": "soft"})],
        clock=Clock(),
        limits={"t1": tlimits()},
    )
    await run_visit(d)
    assert by_id(d)["a-r"].demoted == "cadence: 1 visits tonight already"
    assert (await run_visit(d)).name.startswith("a")


def test_a_cadence_limit_must_be_hard_or_soft():
    with pytest.raises(ValueError, match="limit: 'sometimes'"):
        make([group("x", cadence={"max_per_night": 1, "limit": "sometimes"})])
    with pytest.raises(ValueError, match="a limit applies to max_per_night"):
        make([group("x", cadence={"limit": "soft"})])
    # A hard limit is the default and is not written back out.
    d = make([group("x", cadence={"max_per_night": 1, "limit": "hard"})])
    assert d.requests["x-r"].cadence.to_dict() == {"min_interval": 0.0, "max_per_night": 1}


async def test_an_offset_guided_request_carries_its_guide_star():
    g = group("faint", ha=-1)
    c = g["requests"][0]["configurations"][0]
    c["target"].update(proper_motion_ra=12.0, proper_motion_dec=-3.0, epoch=2016.0)
    c["guiding_config"] = {
        "mode": "ON",
        "extra_params": {"guide": "offset", "offset_star": {"ra": 1.0, "dec": 2.0}},
    }
    d = make([g, group("plain")], limits={"t1": tlimits()})
    obs = d._make_observation(d._new_visit(d.requests["faint-r"], NIGHT, 0.0))
    assert obs.guide and obs.guide_offset["star"] == {"ra": 1.0, "dec": 2.0}
    t = obs.guide_offset["target"]
    assert (t["pmra"], t["pmdec"], t["epoch"]) == (12.0, -3.0, 2016.0)
    assert obs.guide_offset["site"]["latitude"] == MINERVA.latitude
    plain = d._make_observation(d._new_visit(d.requests["plain-r"], NIGHT, 0.0))
    assert plain.guide_offset is None


#: A generic guiding model for "auto" (test values, not a site's).
GUIDING = {
    "aperture": 1.0,
    "fiber_diameter": 2.0,
    "plate_scale": 0.3,
    "read_noise": 2.0,
    "throughput": 0.1,
    "exposure": 1.0,
}


async def test_guide_auto_follows_the_recommendation(tmp_path):
    from robofast.plan_record import PlanRecord, read_record

    def auto(gid, mag):
        g = group(gid, ha=-1)
        g["requests"][0]["configurations"][0]["guiding_config"] = {
            "mode": "ON",
            "extra_params": {"guide": "auto", "target_mag": mag},
        }
        return g

    rec = PlanRecord(tmp_path, rule=NightRule(longitude=MINERVA.longitude))
    d = make(
        [auto("faint", 19.0), auto("bright", 9.0)],
        limits={"t1": tlimits()},
        instruments={"imager": {"type": "imager", "guiding": GUIDING}},
        record=rec,
    )
    visit = d._new_visit(d.requests["faint-r"], NIGHT, 0.0)
    obs = d._make_observation(visit)
    plan = visit.guide["faint-c"]
    assert plan["on"] == "offset" and obs.guide_offset["star"] == "auto"
    assert "too faint" in plan["recommendation"]["reason"]
    visit = d._new_visit(d.requests["bright-r"], NIGHT, 0.0)
    obs = d._make_observation(visit)
    assert visit.guide["bright-c"]["on"] == "annulus" and obs.guide_offset is None
    # The decision record says how and why.
    await d.next_observation("t1")
    decision = next(
        e for e in read_record(next(tmp_path.glob("*.jsonl"))) if e.get("kind") == "decision"
    )
    assert decision["guide"]["on"] in ("annulus", "offset")
    assert "recommendation" in decision["guide"]
    # No model, or no magnitude: guide on the target, and say why.
    d = make([auto("faint", 19.0)], limits={"t1": tlimits()})
    visit = d._new_visit(d.requests["faint-r"], NIGHT, 0.0)
    assert d._make_observation(visit).guide_offset is None
    assert "no guiding model" in visit.guide["faint-c"]["reason"]
    with pytest.raises(ValueError, match=r"instruments\.imager\.guiding"):
        make(
            [], limits={"t1": tlimits()}, instruments={"imager": {"type": "imager", "guiding": {}}}
        )


async def test_one_request_on_one_telescope_at_a_time():
    d = make([group("a", count=2, ics=[ic(1), ic(2)])])
    obs = await d.next_observation("t1")
    assert obs.exptime == 1
    assert "in progress on t1" in _reasons(d, "a-r", "t2")
    assert isinstance(await d.next_observation("t2"), Idle)


# -- errors never mean observable ---------------------------------------------------


def test_an_exception_excludes_only_that_target(monkeypatch, caplog):
    d = make([group("good"), group("bad"), group("also-good")])
    real = DispatchScheduler._sky_checks

    def boom(self, limits, cand, *args):
        if cand.request.id == "bad-r":
            raise RuntimeError("ephemeris exploded")
        return real(self, limits, cand, *args)

    monkeypatch.setattr(DispatchScheduler, "_sky_checks", boom)
    with caplog.at_level(logging.ERROR, logger="robofast.dispatch"):
        c = by_id(d)
    assert not c["bad-r"].ok and "ephemeris exploded" in c["bad-r"].reasons[0]
    assert c["good-r"].ok and c["also-good-r"].ok
    assert d.errors[-1][1] == "bad-r"
    assert "bad-r" in caplog.text and "excluded" in caplog.text


def test_a_failed_position_is_not_observable(monkeypatch):
    """A target whose position cannot be computed is excluded; the vectorized
    computation falls back to one at a time, so the others are unaffected."""
    d = make([group("good"), group("bad")])

    class Garbage:  # past validation: ra_hours comes out as a string
        def __truediv__(self, other):
            return "garbage"

    d.requests["bad-r"].configurations[0].target.ra = Garbage()
    c = by_id(d)
    assert c["good-r"].ok
    assert not c["bad-r"].ok and c["bad-r"].reasons


def test_a_non_finite_score_is_an_error(monkeypatch):
    d = make([group("a")])
    monkeypatch.setattr(sky, "airmass", lambda alt: math.nan)
    c = by_id(d)["a-r"]
    assert not c.ok and "NaN" in c.reasons[0]


# -- visits and reports ---------------------------------------------------------------


async def test_a_visit_runs_every_instrument_config_in_order():
    d = make([group("a", ics=[ic(1, 2), ic(2, filter="gp")])])
    first = await run_visit(d)
    assert (first.exptime, first.count) == (1, 2)
    assert d.status("a-c") is Status.PENDING
    second = await run_visit(d)
    assert second.exptime == 2 and second.name.endswith("#1]")
    assert d.status("a-c") is Status.COMPLETED  # one-shot
    assert isinstance(await d.next_observation("t1"), Idle)


async def test_interrupted_is_requeued_and_failed_counts_attempts():
    clock = Clock()
    d = make([group("a", max_attempts=2)], clock=clock)
    await run_visit(d, outcome="interrupted")
    assert d.status("a-c") is Status.ATTEMPTED
    await run_visit(d, outcome="failed")
    assert d.status("a-c") is Status.ATTEMPTED
    clock.advance(3601)  # past the failure backoff
    await run_visit(d, outcome="failed")
    assert d.status("a-c") is Status.FAILED
    clock.advance(3601)
    assert isinstance(await d.next_observation("t1"), Idle)


async def test_a_failed_configuration_is_not_retried_at_once():
    """n20261213: HIP57361 failed (too faint to acquire) and was picked
    again at once, over and over; a just-failed configuration waits
    failure_backoff, and other targets go first meanwhile."""
    clock = Clock()
    d = make([group("a", priority=3), group("b", priority=1)], clock=clock)
    first = await run_visit(d, outcome="failed")
    assert first.name.startswith("a ")
    assert "backoff: a-c failed 0 min ago" in _reasons(d, "a-r")
    nxt = await d.next_observation("t1")
    assert nxt.name.startswith("b ")
    d.report("t1", nxt, "interrupted", 0)
    clock.advance(3601)
    again = await d.next_observation("t1")
    assert again.name.startswith("a ")


@pytest.mark.parametrize("cause", ["telescope", "spectrograph"])
async def test_regression_20261214_a_device_fault_does_not_back_off_the_target(cause):
    """Fault night seed 3: a mount timeout failed the only spectrum target,
    and the new backoff then kept it out for an hour after the telescope
    and the spectrograph were fine. A failure the sequencer marks as a
    device's counts towards max_attempts but starts no backoff."""
    clock = Clock()
    d = make([group("a", priority=3), group("b", priority=1)], clock=clock)
    obs = await d.next_observation("t1")
    obs.failure = cause
    d.report("t1", obs, "failed", 0)
    assert d.failures_tonight("a-c") == 1
    assert (await d.next_observation("t1")).name.startswith("a ")


async def test_a_target_failure_backs_off_and_survives_a_restart(tmp_path):
    clock = Clock()
    state = tmp_path / "state.json"
    d = make([group("a", priority=3), group("b", priority=1)], clock=clock, state=state)
    obs = await d.next_observation("t1")
    obs.failure = "target"
    d.report("t1", obs, "failed", 0)
    d2 = make([group("a", priority=3), group("b", priority=1)], clock=clock, state=state)
    assert "backoff: a-c failed 0 min ago" in _reasons(d2, "a-r")


async def test_no_backoff_when_disabled():
    d = make([group("a")], config=DispatchConfig(failure_backoff=0))
    await run_visit(d, outcome="failed")
    assert (await d.next_observation("t1")).name.startswith("a ")


async def test_max_attempts_is_per_night():
    """n20261210-13: failure counts never reset, so targets that failed on
    bad nights (wind, a lost guider) were FAILED for good. max_attempts
    counts tonight's failures; on the next night the target is back."""
    clock = Clock()
    d = make([group("a", max_attempts=2)], clock=clock)
    await run_visit(d, outcome="failed")
    clock.advance(3601)
    await run_visit(d, outcome="failed")
    assert d.status("a-c") is Status.FAILED
    assert d.failures_tonight("a-c") == 2
    clock.advance(86400 - 3601)  # the same time next night
    assert d.failures_tonight("a-c") == 0
    obs = await run_visit(d, outcome="failed")  # back, as ATTEMPTED
    assert obs.name.startswith("a ")
    assert d.status("a-c") is Status.ATTEMPTED  # one failure tonight


async def test_failures_survive_a_restart_and_are_revived_the_next_night(tmp_path):
    state = tmp_path / "state.json"
    clock = Clock()
    d = make([group("a", max_attempts=1)], clock=clock, state=state)
    await run_visit(d, outcome="failed")
    assert d.status("a-c") is Status.FAILED
    again = make([group("a", max_attempts=1)], clock=clock, state=state)
    assert again.status("a-c") is Status.FAILED  # still tonight
    assert again.failed_at["a-c"] == [NIGHT]
    # The next night it is back.
    clock.advance(86400)
    again.evaluate("t1")
    assert again.status("a-c") is Status.ATTEMPTED
    # FAILED with no failure on record (refused, or a state from before
    # failed_at) cannot be told from a refusal: it stays FAILED.
    data = json.loads(state.read_text())
    del data["failed_at"]
    state.write_text(json.dumps(data))
    old = make([group("a", max_attempts=1)], clock=clock, state=state)
    assert old.status("a-c") is Status.FAILED
    old.evaluate("t1")
    assert old.status("a-c") is Status.FAILED


async def test_a_visit_is_abandoned_if_it_becomes_unobservable():
    clock = Clock()
    d = make(
        [group("a", ha=4.6, ics=[ic(60), ic(60)]), group("b", ha=-2)],
        clock=clock,
        config=DispatchConfig(w_setting=10),
    )
    obs = await run_visit(d)
    assert obs.name.startswith("a ")
    clock.advance(3 * 3600)  # "a" has set meanwhile
    nxt = await d.next_observation("t1")
    assert nxt.name.startswith("b ")
    assert d.status("a-c") is Status.ATTEMPTED


async def test_unexpected_reports_are_ignored():
    d = make([group("a")])
    d.report("t1", Observation("stray"), "complete", 1)
    assert d.status("a-c") is Status.PENDING


async def test_expiry_of_windows():
    clock = Clock()
    end = NIGHT + timedelta(hours=1)
    d = make(
        [group("a", windows=[{"start": "2026-11-14T00:00:00Z", "end": end.isoformat()}])],
        clock=clock,
    )
    clock.advance(7200)
    await d.next_observation("t1")
    assert d.status("a-c") is Status.EXPIRED


# -- persistence -------------------------------------------------------------------------


async def test_history_and_status_survive_a_restart(tmp_path):
    state = tmp_path / "state.json"
    groups = [group("standing", cadence={"min_interval": 3600}), group("once", priority=0.1)]
    clock = Clock()
    d = make(groups, clock=clock, state=state)
    await run_visit(d)  # standing (higher priority)
    clock.advance(60)
    await run_visit(d)  # once
    assert d.status("once-c") is Status.COMPLETED
    again = make(groups, clock=clock, state=state)
    assert again.status("once-c") is Status.COMPLETED
    assert again.visits["standing-r"] == [NIGHT]
    assert "too soon" in _reasons(again, "standing-r")
    assert isinstance(await again.next_observation("t1"), Idle)


async def test_a_corrupt_state_file_is_moved_aside(tmp_path, caplog):
    state = tmp_path / "state.json"
    state.write_text("{not json")
    with caplog.at_level(logging.ERROR):
        d = make([group("a")], state=state)
    assert not state.exists()
    assert list(tmp_path.glob("state.json.corrupt-*"))
    assert "unreadable" in caplog.text
    await run_visit(d)
    assert json.loads(state.read_text())["configurations"]["a-c"]["status"] == "COMPLETED"


# -- targets of opportunity ----------------------------------------------------------------


def too(policy="now", deadline=NIGHT + timedelta(hours=2), cls=1) -> dict:
    return {"deadline": deadline.isoformat(), "policy": policy, "priority_class": cls}


class Preempts:
    """Records preempt calls; ``accept`` says what to answer."""

    def __init__(self, accept: bool = True) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.accept = accept

    def __call__(self, telescope: str, policy: str, reason: str) -> bool:
        self.calls.append((telescope, policy, reason))
        return self.accept


async def _busy(d, *telescopes):
    for t in telescopes:
        assert isinstance(await d.next_observation(t), Observation)


async def test_too_ranks_above_everything():
    d = make([group("normal", priority=100)])
    await d.submit_too(group("burst", priority=0.1, too=too("next")))
    assert (await d.next_observation("t1")).name.startswith("burst ")


@pytest.mark.parametrize("policy", ["now", "now-after-readout"])
async def test_too_preempts_the_lowest_ranked_busy_telescope(policy):
    d = make([group("hi", priority=5), group("lo", priority=1)])
    p = Preempts()
    d.set_preempt_callback(p)
    await _busy(d, "t1", "t2")  # t1 takes "hi", t2 "lo"
    await d.submit_too(group("burst", too=too(policy)))
    assert p.calls == [("t2", policy, "ToO burst-r")]
    # Reserved for t2: t1 finishing first does not take it.
    d.report("t1", d._current["t1"].obs, "complete", 1)
    assert isinstance(await d.next_observation("t1"), Idle)
    d.report("t2", d._current["t2"].obs, "interrupted", 0)
    assert (await d.next_observation("t2")).name.startswith("burst ")
    assert d.status("lo-c") is Status.ATTEMPTED


async def test_too_with_policy_next_interrupts_nothing():
    d = make([group("a"), group("b")])
    p = Preempts()
    d.set_preempt_callback(p)
    await _busy(d, "t1", "t2")
    await d.submit_too(group("burst", too=too("next")))
    assert p.calls == []
    d.report("t2", d._current["t2"].obs, "complete", 1)
    assert (await d.next_observation("t2")).name.startswith("burst ")


async def test_too_wakes_an_idle_telescope_instead_of_preempting():
    d = make([group("a", telescopes=["t1"])])
    p = Preempts()
    d.set_preempt_callback(p)
    await _busy(d, "t1")
    assert isinstance(await d.next_observation("t2"), Idle)
    await d.submit_too(group("burst", too=too("now")))
    assert p.calls == [("t2", "next", "ToO burst-r")]


async def test_too_only_for_eligible_telescopes():
    d = make([group("a"), group("b")])
    p = Preempts()
    d.set_preempt_callback(p)
    await _busy(d, "t1", "t2")
    await d.submit_too(group("burst", too=too("now"), telescopes=["t1"]))
    assert [c[0] for c in p.calls] == ["t1"]


async def test_unobservable_too_waits_then_expires():
    clock = Clock()
    d = make([group("a")], clock=clock)
    p = Preempts()
    d.set_preempt_callback(p)
    await _busy(d, "t1")
    # Below the horizon until well after its deadline.
    await d.submit_too(group("burst", ha=9.0, too=too("now", deadline=NIGHT + timedelta(hours=1))))
    assert p.calls == []
    assert d.status("burst-c") is Status.PENDING
    clock.advance(1800)
    d.check_toos()
    assert p.calls == [] and d.status("burst-c") is Status.PENDING
    clock.advance(1801)
    d.check_toos()
    assert d.status("burst-c") is Status.EXPIRED


async def test_too_that_rises_is_taken_when_it_becomes_observable():
    clock = Clock()
    d = make([group("a"), group("b")], clock=clock)
    p = Preempts()
    d.set_preempt_callback(p)
    await _busy(d, "t1", "t2")
    # 5.3 h east of the meridian, dec 20: below 21 deg now, up within an hour.
    g = group("rising", ha=-5.3, too=too("now", deadline=NIGHT + timedelta(hours=3)))
    assert alt_now(g) < 21 < alt_now(g, NIGHT + timedelta(hours=1))
    await d.submit_too(g)
    assert p.calls == []
    clock.advance(3600)
    d.check_toos()
    assert len(p.calls) == 1


async def test_refused_preemption_is_retried_later():
    """The sequencer refuses while the enclosure is closed; the ToO is not
    reserved, and the next check (after reopening) tries again."""
    d = make([group("a"), group("b")])
    p = Preempts(accept=False)
    d.set_preempt_callback(p)
    await _busy(d, "t1", "t2")
    await d.submit_too(group("burst", too=too("now")))
    assert len(p.calls) == 1 and d._too["burst-r"].reserved_for is None
    p.accept = True
    d.check_toos()
    assert len(p.calls) == 2 and d._too["burst-r"].reserved_for is not None


async def test_repeated_toos():
    """A higher-class ToO preempts a telescope doing a lower-class one; an
    equal-class ToO waits its turn."""
    d = make([group("a")], limits={"t1": tlimits()})
    p = Preempts()
    d.set_preempt_callback(p)
    await _busy(d, "t1")
    await d.submit_too(group("first", too=too("now", cls=1)))
    assert len(p.calls) == 1
    d.report("t1", d._current["t1"].obs, "interrupted", 0)
    assert (await d.next_observation("t1")).name.startswith("first ")
    await d.submit_too(group("same", too=too("now", cls=1)))
    assert len(p.calls) == 1  # equal class: no preemption
    await d.submit_too(group("urgent", too=too("now", cls=2)))
    assert p.calls[-1] == ("t1", "now", "ToO urgent-r")
    d.report("t1", d._current["t1"].obs, "interrupted", 0)
    order = []
    for _ in range(4):
        obs = await d.next_observation("t1")
        if not isinstance(obs, Observation):
            break
        order.append(obs.name.split()[0])
        d.report("t1", obs, "complete", obs.count)
    # urgent, then the two class-1 ToOs (earliest deadline, then id), then normal work.
    assert order == ["urgent", "first", "same", "a"]
    assert d.status("first-c") is Status.COMPLETED


async def test_too_outranks_a_visit_in_progress():
    d = make([group("a", ics=[ic(1), ic(1)])], limits={"t1": tlimits()})
    await run_visit(d)  # first half of "a"
    await d.submit_too(group("burst", too=too("next")))
    assert (await d.next_observation("t1")).name.startswith("burst ")
    assert d.status("a-c") is Status.ATTEMPTED


async def test_submit_too_validation():
    d = make([group("a")])
    with pytest.raises(ValueError, match="is not a ToO"):
        await d.submit_too(group("plain"))
    with pytest.raises(ValueError, match="already in use"):
        await d.submit_too(group("a", too=too()))


async def test_toos_survive_a_restart(tmp_path):
    state = tmp_path / "state.json"
    d = make([group("a")], state=state)
    await d.submit_too(group("burst", too=too("next")))
    again = make([group("a")], state=state)
    assert (await again.next_observation("t1")).name.startswith("burst ")


async def test_dropbox(tmp_path):
    box = tmp_path / "too"
    box.mkdir()
    d = make([group("a")], too_dropbox=box)
    (box / "1-good.json").write_text(json.dumps(group("burst", too=too("next"))))
    (box / "2-normal.json").write_text(json.dumps(group("plain")))  # not a ToO: also fine
    bad = group("nope")
    del bad["requests"]
    (box / "3-bad.json").write_text(json.dumps(bad))
    (box / "4-cancel.json").write_text(json.dumps({"cancel": "plain"}))
    (box / "5-cancel.json").write_text(json.dumps({"cancel": "unknown"}))
    (box / "partial.json.tmp").write_text("{")
    assert await d.poll_dropbox() == ["burst", "plain", "plain"]
    assert (box / "accepted" / "1-good.json").exists()
    assert (box / "rejected" / "3-bad.json").exists()
    assert "missing ['requests']" in (box / "rejected" / "3-bad.json.error").read_text()
    assert "unknown request group" in (box / "rejected" / "5-cancel.json.error").read_text()
    assert (box / "partial.json.tmp").exists()  # not a .json: left alone
    assert d.status("plain-c") is Status.CANCELED
    assert "burst-r" in d.requests


# -- configuration ------------------------------------------------------------------------------


def _example(tmp_path) -> dict:
    cfg = json.loads((SITES / "minerva" / "dispatch.example.json").read_text())
    for name in ("requests.example.json",):
        (tmp_path / name).write_text((SITES / "minerva" / name).read_text())
    return cfg


async def test_example_plan_entry(tmp_path):
    cfg = _example(tmp_path)
    plan = plan_from_config(cfg, ["t1", "t2"], base=tmp_path)
    assert isinstance(plan, DispatchScheduler)
    assert plan.limits["t1"].instruments == ["spectrograph", "imager"]
    assert plan.state_path == tmp_path / "dispatch-state.json"
    assert (tmp_path / "too-dropbox").is_dir()
    assert len(plan.groups) >= 8
    plan.clock = Clock()
    obs = await plan.next_observation("t1")
    assert isinstance(obs, Observation) and obs.light


def test_config_errors(tmp_path):
    cfg = _example(tmp_path)
    with pytest.raises(ValueError, match="unknown telescopes"):
        plan_from_config({**cfg, "telescopes": {"t9": {}}}, ["t1", "t2"], base=tmp_path)
    with pytest.raises(ValueError, match="unknown keys"):
        plan_from_config({**cfg, "w_bogus": 1}, ["t1", "t2"], base=tmp_path)
    with pytest.raises(ValueError, match="'site'"):
        plan_from_config({"type": "dispatch"}, ["t1"])
    with pytest.raises(ValueError, match=r"no entry for \['t2'\]"):
        plan_from_config(
            {**cfg, "telescopes": {"t1": cfg["telescopes"]["t1"]}}, ["t1", "t2"], base=tmp_path
        )
    with pytest.raises(
        ValueError, match=r"telescopes\.t1: missing required key\(s\) min_alt, max_alt"
    ):
        dispatch_from_config(
            {
                "site": {"latitude": 0, "longitude": 0},
                "telescopes": {"t1": {"instruments": []}},
            },
            ["t1"],
        )
    with pytest.raises(ValueError, match="empty altitude"):
        dispatch_from_config(
            {
                "site": {"latitude": 0, "longitude": 0},
                "telescopes": {"t1": {"instruments": ["imager"], "min_alt": 50, "max_alt": 40}},
            },
            ["t1"],
        )


def test_a_plug_ins_importer_in_the_plan_entry(tmp_path):
    (tmp_path / "targets.csv").write_text(
        "name,ra,dec,exptime,priority,active\nHD 1,1.5,20,300,5,1\n"
    )
    entry = {
        "site": {"latitude": 31.68, "longitude": -110.88},
        "plugins": ["robofast.sites.minerva"],
        "imports": [{"type": "minerva.legacy_csv", "path": "targets.csv"}],
        "telescopes": {"t1": {"instruments": ["imager"], "min_alt": 21, "max_alt": 83}},
    }
    d = dispatch_from_config(entry, ["t1"], base=tmp_path)
    assert list(d.requests) == ["HD_1/r"]
    with pytest.raises(ValueError, match="request importer 'nope' is not one of"):
        dispatch_from_config({**entry, "imports": [{"type": "nope", "path": "x"}]}, ["t1"])
    # The former key says where it went.
    with pytest.raises(ValueError, match="'legacy_csv' is now an entry of 'imports'"):
        dispatch_from_config({**entry, "legacy_csv": "targets.csv"}, ["t1"], base=tmp_path)


def test_requests_inline():
    d = dispatch_from_config(
        {
            "site": {"latitude": 31.68, "longitude": -110.88},
            "requests": [group("a")],
            "telescopes": {"t1": {"instruments": ["imager"], "min_alt": 21, "max_alt": 83}},
        },
        ["t1"],
    )
    assert isinstance(d.groups["a"], RequestGroup)


async def test_sequencer_service_builds_a_dispatch_plan(tmp_path):
    """The service wires the plan's preempt callback to the sequencer."""
    from robofast.config import load_config
    from robofast.sequencer_service import build, load_plan
    from robofast.timeline import Timeline

    _example(tmp_path)
    (tmp_path / "dispatch.json").write_text(
        (SITES / "minerva" / "dispatch.example.json").read_text()
    )
    config = load_config(SITES / "minerva" / "aqawan1.json")
    plan = load_plan(tmp_path / "dispatch.json", ["t1", "t2"])
    seq, remote = build(config, Timeline(), plan=plan)
    try:
        # aqawan1.json has operator_control: the console's hold wraps the plan.
        assert seq.plan.inner is plan and plan._preempt == seq.preempt
        assert plan.dropbox == tmp_path / "too-dropbox"
    finally:
        await remote.aclose()


async def test_serve_takes_dropped_toos(tmp_path):
    import asyncio

    box = tmp_path / "too"
    box.mkdir()
    d = make([group("a")], too_dropbox=box, config=DispatchConfig(too_poll=0.02))
    task = asyncio.create_task(d.serve())
    try:
        (box / "x.json").write_text(json.dumps(group("burst", too=too("next"))))
        for _ in range(100):
            if "burst-r" in d.requests:
                break
            await asyncio.sleep(0.02)
        assert "burst-r" in d.requests
    finally:
        task.cancel()


async def test_two_toos_preempt_two_telescopes():
    d = make([group("hi", priority=5), group("lo", priority=1)])
    p = Preempts()
    d.set_preempt_callback(p)
    await _busy(d, "t1", "t2")
    await d.submit_too(group("one", too=too("now")))
    await d.submit_too(group("two", too=too("now")))
    assert [c[0] for c in p.calls] == ["t2", "t1"]  # lowest-ranked first, then the other


async def test_a_calstage_position_is_a_hard_constraint_and_reaches_the_observation():
    cal = {"exposure_time": 30, "optical_elements": {"calstage": "sky"}}
    limits = {"t1": tlimits(calstage=["out", "sky", "science"]), "t2": tlimits()}
    d = make([group("a", ics=[cal])], limits=limits)
    assert by_id(d, "t1")["a-r"].ok
    c = by_id(d, "t2")["a-r"]
    assert not c.ok and "t2 has no calstage position 'sky'" in c.reasons
    obs = await run_visit(d, "t1")
    assert obs.calstage == "sky"


async def test_regression_20261125_idle_until_the_next_window_opens():
    """night1124: about 30 s of every spectrum cycle was spent idle, because
    a request's window opened between polls (idle_poll). Now the idle wait
    ends when the soonest pending window opens."""
    opens = NIGHT + timedelta(seconds=95)
    d = make(
        [group("w", windows=[{"start": opens.isoformat(), "end": "2026-11-16T00:00:00Z"}])],
        config=DispatchConfig(idle_poll=600.0),
    )
    idle = await d.next_observation("t1")
    assert isinstance(idle, Idle) and idle.seconds == pytest.approx(96.0)
    peeked = await d.peek("t1")
    assert isinstance(peeked, Idle) and peeked.seconds == pytest.approx(96.0)
    # Nothing pending opens later: the full idle_poll.
    d2 = make([], config=DispatchConfig(idle_poll=600.0))
    assert (await d2.next_observation("t1")).seconds == 600.0


async def test_a_new_request_wakes_an_idle_telescope():
    d = make([])
    p = Preempts()
    d.set_preempt_callback(p)
    assert isinstance(await d.next_observation("t1"), Idle)
    await d.submit(group("new"))
    assert p.calls == [("t1", "next", "new request group new")]
