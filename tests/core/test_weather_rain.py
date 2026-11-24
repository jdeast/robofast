"""Rain rules (JDE 2026-11-23, "All 3 and enforce rain"), unit level.

The counter glitch guard, the intensity gate and the sensor-fault alarm, on
an :class:`Evaluator` fed :class:`Reading` objects directly. Shapes come
from the 11-year replay of MINERVA's legacy weather log (2015-06..2026-11):
the WXT510 counter falling back to an old value and jumping back
(2024-07-18, 2023-09-29), dry single intensity ticks, and the 2021-02/03
sensor fault (~170 mm counted at 9-34 % humidity). The shipped MINERVA
config is tested end to end in ``test_weather_redis.py``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest

from robofast.weather_eval import (
    SAFE,
    UNSAFE,
    Evaluator,
    RainCounter,
    RainFaultAlarm,
    RainRateGate,
    RainRule,
    SourceSpec,
)
from robofast.weather_sources import Reading

T0 = datetime(2026, 11, 23, 6, 0, 0, tzinfo=UTC)


class Station:
    """One rain-only source, polled once a minute, evaluated at the poll."""

    def __init__(self, **spec) -> None:
        spec.setdefault("rain", {"rain_wxt": RainRule(600, 0.1)})
        spec.setdefault("rain_rates", {"rain_intensity": 0.0})
        self.ev = Evaluator([SourceSpec("wx", **spec)], rain_hold=3600)
        self.now = T0
        self.values = {"rain_wxt": 137.91, "rain_intensity": 0.0, "humidity": 30.0}

    def poll(self, advance: float = 60.0, **values):
        self.now += timedelta(seconds=advance)
        self.values.update(values)
        reading = Reading("wx", self.now, dict(self.values))
        return self.ev.evaluate(self.now, {"wx": reading})


# -- the counter glitch guard -----------------------------------------------------


@pytest.mark.parametrize(
    ("before", "fallback"),
    [
        (1865.77, 1683.57),  # 2024-07-18 17:08: an old value, then back
        (1556.40, 9.34),  # 2023-09-29 06:13: near zero, then back
    ],
)
def test_counter_fall_back_and_jump_back_is_not_rain(before, fallback, caplog):
    st = Station(rain_rates={})
    assert st.poll(rain_wxt=before).state == SAFE
    ev = st.poll(rain_wxt=fallback)  # the fall: a reset, as before
    assert ev.state == SAFE
    assert any("counter reset" in n for n in ev.sources["wx"].notes)
    st.poll(rain_wxt=fallback)
    with caplog.at_level(logging.WARNING, logger="robofast.weather_eval"):
        ev = st.poll(rain_wxt=before)  # and the jump back: +182 / +1547 mm
    assert ev.state == SAFE, ev.reasons
    assert ev.rain_until is None and ev.would_close == []
    notes = [n for n in ev.sources["wx"].notes if "counter jump" in n]
    assert notes and "new baseline, not rain" in notes[0]
    assert any("counter jump" in r.getMessage() for r in caplog.records)
    # The jump is logged once, not at every re-evaluation of the same reading.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="robofast.weather_eval"):
        st.ev.evaluate(st.now, {"wx": Reading("wx", st.now, dict(st.values))})
    assert not caplog.records
    # Real rain after the glitch is counted from the new baseline.
    assert st.poll(rain_wxt=before + 0.05).state == SAFE
    assert st.poll(rain_wxt=before + 0.12).state == UNSAFE


def test_real_counter_rain_still_triggers():
    st = Station(rain_rates={})
    assert st.poll().state == SAFE
    assert st.poll(rain_wxt=137.96).state == SAFE  # +0.05 mm
    ev = st.poll(rain_wxt=138.02)  # +0.11 mm within 600 s
    assert ev.state == UNSAFE
    assert any(r.startswith("rain: wx.rain_wxt +0.11 in 600 s") for r in ev.reasons)


def test_a_big_real_downpour_step_is_still_rain_from_the_rate():
    """A rise above max_step is never counter rain, but the intensity still is."""
    st = Station()
    st.poll()
    ev = st.poll(rain_wxt=143.0, rain_intensity=60.0, humidity=90.0)
    assert ev.state == UNSAFE
    assert any("rain_intensity=60 > 0" in r for r in ev.reasons)


def test_daily_reset_still_works():
    st = Station(rain_rates={})
    st.poll(rain_wxt=12.70)
    ev = st.poll(rain_wxt=0.0)  # the daily reset (wxt510Rain 2015-2022)
    assert ev.state == SAFE
    assert any("counter reset (12.7 -> 0)" in n for n in ev.sources["wx"].notes)
    assert st.poll(rain_wxt=0.05).state == SAFE
    assert st.poll(rain_wxt=0.15).state == UNSAFE  # rain counted from the reset


def test_counter_jump_rule_unit():
    c = RainCounter(RainRule(600, 0.1, max_step=5.0))
    assert c.add(T0, 100.0) is None
    assert c.add(T0 + timedelta(seconds=60), 104.9) is None  # +4.9: a real (huge) step
    assert c.raining()
    note = c.add(T0 + timedelta(seconds=120), 110.0)  # +5.1
    assert note is not None and note.startswith("counter jump (+5.1")
    assert c.increase() == 0.0 and not c.raining()
    off = RainCounter(RainRule(600, 0.1, max_step=None))
    off.add(T0, 100.0)
    assert off.add(T0 + timedelta(seconds=60), 1000.0) is None and off.raining()


@pytest.mark.parametrize(
    ("spec", "expect"),
    [
        ({"window": 600, "threshold": 0.1}, 5.0),
        ({"window": 600, "threshold": 0.1, "max_step": 2}, 2.0),
        ({"window": 600, "threshold": 0.1, "max_step": None}, None),
    ],
)
def test_max_step_config(spec, expect):
    assert RainRule.parse(spec, "x").max_step == expect


def test_max_step_must_exceed_the_threshold():
    with pytest.raises(ValueError, match="max_step must exceed threshold"):
        RainRule.parse({"window": 600, "threshold": 0.1, "max_step": 0.05}, "x")


# -- the intensity gate -------------------------------------------------------------


def gated(**gate) -> Station:
    return Station(rain={}, rain_rate_gate=RainRateGate(**gate))


def test_a_lone_intensity_tick_in_dry_air_is_not_rain():
    st = gated()
    st.poll()
    ev = st.poll(rain_intensity=0.6, humidity=50.0)
    assert ev.state == SAFE and ev.rain_until is None
    assert any(
        "not counted yet: poll 1 of 3 in a row, humidity 50 < 75" in n
        for n in ev.sources["wx"].notes
    )
    assert st.poll(rain_intensity=0.0).state == SAFE
    assert st.poll(rain_intensity=0.6).state == SAFE  # the count restarted


def test_two_consecutive_ticks_are_not_rain_three_are():
    st = gated()
    st.poll(humidity=50.0)
    assert st.poll(rain_intensity=0.6).state == SAFE
    assert st.poll(rain_intensity=0.4).state == SAFE
    ev = st.poll(rain_intensity=0.5)
    assert ev.state == UNSAFE
    assert any("wx.rain_intensity=0.5 > 0 (3 polls in a row)" in r for r in ev.reasons)


def test_a_repeated_reading_counts_once():
    """The bridge evaluates every 5 s on the same reading: one poll."""
    st = gated()
    st.poll(humidity=50.0)
    st.poll(rain_intensity=0.6)
    reading = Reading("wx", st.now, dict(st.values))
    for _ in range(5):
        assert st.ev.evaluate(st.now, {"wx": reading}).state == SAFE
    assert st.poll().state == SAFE  # poll 2
    assert st.poll().state == UNSAFE  # poll 3


def test_a_gap_restarts_the_count():
    st = gated()
    st.poll(humidity=50.0)
    st.poll(rain_intensity=0.6)
    st.poll()
    assert st.poll(advance=400).state == SAFE  # > stale_after (300 s) later: poll 1 again


def test_one_tick_in_humid_air_is_rain():
    st = gated()
    st.poll()
    ev = st.poll(rain_intensity=0.2, humidity=80.0)
    assert ev.state == UNSAFE
    assert any("wx.rain_intensity=0.2 > 0 (humidity 80 >= 75)" in r for r in ev.reasons)


def test_humidity_at_the_gate_level_counts():
    st = gated()
    st.poll()
    assert st.poll(rain_intensity=0.2, humidity=75.0).state == UNSAFE


def test_missing_humidity_falls_back_to_consecutive_polls():
    st = gated()
    st.poll()
    del st.values["humidity"]
    ev = st.poll(rain_intensity=0.6)
    assert ev.state == SAFE
    assert any("humidity missing: consecutive polls only" in n for n in ev.sources["wx"].notes)
    assert st.poll().state == SAFE
    assert st.poll().state == UNSAFE


def test_gate_settings_are_configurable():
    st = gated(humidity=None, consecutive=2)  # no humidity path at all
    st.poll()
    assert st.poll(rain_intensity=0.6, humidity=99.0).state == SAFE
    assert st.poll().state == UNSAFE
    st = gated(humidity_field="rh", humidity=60.0)
    st.poll()
    assert st.poll(rain_intensity=0.6, rh=65.0).state == UNSAFE


def test_without_a_gate_every_tick_is_rain():
    st = Station(rain={})
    st.poll()
    assert st.poll(rain_intensity=0.6, humidity=10.0).state == UNSAFE


def test_the_counter_rule_is_not_gated():
    st = Station(rain_rate_gate=RainRateGate())
    st.poll()
    st.poll(rain_wxt=137.96)
    assert st.poll(rain_wxt=138.02).state == UNSAFE  # at 30 % humidity


@pytest.mark.parametrize(
    ("spec", "match"),
    [
        ({"consecutive": 0}, "consecutive must be >= 1"),
        ({"humidity": 120}, "humidity must be 0..100"),
        ({"humdity": 70}, "unknown keys"),
    ],
)
def test_gate_config_errors(spec, match):
    with pytest.raises(ValueError, match=match):
        RainRateGate.parse(spec, "x")


def test_gate_defaults():
    assert RainRateGate.parse({}, "x") == RainRateGate("humidity", 75.0, 3)
    assert RainFaultAlarm.parse({}, "x") == RainFaultAlarm("humidity", 7200.0, 40.0)


# -- the sensor-fault alarm ---------------------------------------------------------


def faulty() -> Station:
    return Station(rain_rates={}, rain_fault_alarm=RainFaultAlarm())


def counter_rain(st: Station, minutes: int, step: float = 0.05, **values):
    ev = None
    for _ in range(minutes):
        ev = st.poll(rain_wxt=st.values["rain_wxt"] + step, **values)
    return ev


def test_a_long_hold_in_dry_air_raises_an_alarm_and_keeps_the_hold():
    """2021-02-25..03-01: the WXT counted ~170 mm over 2 days at 9-34 % RH."""
    st = faulty()
    st.poll(humidity=20.0)
    ev = counter_rain(st, 120)  # the hold starts at the 3rd poll: < 2 h held
    assert ev.state == UNSAFE and ev.alarms == []
    since = st.ev.rain_since[True]
    assert (st.now - since).total_seconds() < 7200
    ev = counter_rain(st, 5)
    assert (st.now - since).total_seconds() > 7200
    assert ev.state == UNSAFE  # the hold stays: safety first
    assert len(ev.alarms) == 1
    alarm = ev.alarms[0]
    assert alarm.startswith("rain sensor fault? rain held since ")
    assert "wx.humidity < 40%" in alarm and "the rain hold stays" in alarm
    assert ev.as_dict()["alarms"] == ev.alarms
    assert "alarms=[rain sensor fault?" in ev.line()
    # The text is stable while the fault lasts (the console keys alarms on it).
    assert counter_rain(st, 5).alarms == [alarm]
    # After the "rain" stops the hold still runs its hour, and so does the alarm.
    ev = st.poll()
    assert ev.state == UNSAFE and ev.alarms == [alarm]
    ev = st.poll(advance=3600)
    assert ev.state == SAFE and ev.alarms == []


def test_a_long_hold_in_humid_air_is_no_alarm():
    st = faulty()
    st.poll(humidity=90.0)
    ev = counter_rain(st, 180)
    assert ev.state == UNSAFE and ev.alarms == []


def test_the_dry_spell_must_cover_the_whole_period():
    """Rain that has been held 3 h, but dry for only the last hour: no alarm."""
    st = faulty()
    st.poll(humidity=90.0)
    counter_rain(st, 120)
    ev = counter_rain(st, 60, humidity=30.0)
    assert ev.state == UNSAFE and ev.alarms == []
    ev = counter_rain(st, 62)
    assert ev.alarms  # now dry for > 2 h of the hold


def test_missing_humidity_is_no_alarm():
    st = faulty()
    st.poll()
    del st.values["humidity"]
    assert counter_rain(st, 180).alarms == []


def test_shadow_rain_raises_no_alarm():
    st = Station(rain_rates={}, enforce_rain=False, rain_fault_alarm=RainFaultAlarm())
    st.poll(humidity=20.0)
    ev = counter_rain(st, 180)
    assert ev.state == SAFE and ev.would_close and ev.alarms == []


def test_fault_alarm_settings_are_configurable():
    st = Station(rain_rates={}, rain_fault_alarm=RainFaultAlarm(after=600, humidity_below=60))
    st.poll(humidity=50.0)
    assert counter_rain(st, 10).alarms == []  # held for < 600 s
    assert counter_rain(st, 5).alarms


def test_enforce_rain_values_false_keeps_a_sentinel_shadow_only():
    ev = Evaluator([SourceSpec("wx", enforce_rain=True, enforce_rain_values=False)], rain_hold=3600)
    out = ev.evaluate(T0, {"wx": Reading("wx", T0, {}, rain=True)})
    assert out.state == SAFE
    assert out.would_close and out.would_close[0].startswith("would close: rain: wx reports rain")
