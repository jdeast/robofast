"""The FAU focus prediction (robofast/focus_predict.py; docs/autofocus.md,
"Predicted FAU focus"): FocusModel anchors, the value guards, sigma, the
forced-measure conditions, the sequencer's shadow and predict modes, and
the guide star-size drift monitor."""

from __future__ import annotations

import math

import pytest

from robofast.autofocus import FocusModel, FocusStore, ValueGuards
from robofast.focus_predict import (
    M1_TERM,
    SINALT_TERM,
    FauFocusPredictor,
    FocusDriftMonitor,
    SigmaModel,
)
from robofast.plan import StaticPlan

from .test_rv_spectra import FocusingGuider, events, run_to_end, rv_rig, spectrum_target

SIN = SINALT_TERM
M1 = M1_TERM
#: Example coefficients (um per unit sin(alt), um/K).
MODEL = FocusModel({SIN: 635.0, M1: -82.0}, {SIN: 0.74, M1: 10.5})


def alt_for(s: float) -> float:
    return math.degrees(math.asin(s))


# -- FocusModel anchors -------------------------------------------------------------------


def test_the_anchor_keeps_its_values_and_predicts_from_them():
    m = FocusModel(dict(MODEL.terms), dict(MODEL.reference))
    m.update(24000.0, {SIN: alt_for(0.8), M1: 12.0})
    assert m.anchor == 24000.0
    assert m.anchor_values[SIN] == pytest.approx(0.8)
    assert m.anchor_values[M1] == 12.0
    p = m.predict({SIN: alt_for(0.9), M1: 11.0})
    assert p == pytest.approx(24000.0 + 635.0 * 0.1 - 82.0 * -1.0)


def test_a_value_missing_now_drops_its_term():
    m = FocusModel(dict(MODEL.terms), dict(MODEL.reference))
    m.update(24000.0, {SIN: alt_for(0.8), M1: 12.0})
    how = m.explain({SIN: alt_for(0.8), M1: None})
    assert how["predicted"] == pytest.approx(24000.0)
    assert how["missing"] == [M1]


def test_a_value_missing_at_the_anchor_drops_its_term():
    """Before: a value missing at the anchor counted as its reference,
    shifting every later prediction by c (v_now - ref)."""
    m = FocusModel(dict(MODEL.terms), dict(MODEL.reference))
    m.update(24000.0, {SIN: alt_for(0.8), M1: None})
    assert M1 not in m.anchor_values
    how = m.explain({SIN: alt_for(0.8), M1: 2.0})
    assert how["predicted"] == pytest.approx(24000.0)  # not 24000 - 82 (2 - 10.5)
    assert how["missing"] == [M1]


def test_a_store_without_anchor_values_predicts_as_before(tmp_path):
    """A store written before anchors were kept: zero point + references."""
    path = tmp_path / "focus.json"
    store = FocusStore(path)
    store.data["models"]["t1/fau/-"] = {"zero_point": 24100.0, "updated": "2026-12-01"}
    store.save()
    loaded = FocusStore(path)
    assert loaded.model_anchor("t1/fau/-") == (None, {})
    m = FocusModel(dict(MODEL.terms), dict(MODEL.reference), zero_point=24100.0)
    assert m.predict({SIN: alt_for(0.84), M1: None}) == pytest.approx(24100.0 + 635.0 * 0.1)
    # After a success the store has the anchor and its values.
    m.update(24050.0, {SIN: alt_for(0.84), M1: 9.0})
    loaded.set_model_zero_point("t1/fau/-", m)
    again = FocusStore(path).model_anchor("t1/fau/-")
    assert again[0] == 24050.0 and again[1][M1] == 9.0


# -- the value guards ---------------------------------------------------------------------


def test_temperatures_outside_the_range_are_invalid():
    g = ValueGuards()
    assert g.check(M1, -31.0, 0.0, "t1.ota.m1_temp") is not None
    assert g.check(M1, 46.0, 0.0, "t1.ota.m1_temp") is not None
    assert g.check(M1, 12.0, 0.0, "t1.ota.m1_temp") is None


def test_exactly_zero_is_invalid():
    g = ValueGuards()
    assert "0" in g.check(M1, 0.0, 0.0, "t1.ota.m1_temp")
    assert g.check(SIN, 0.0, 0.0, "t1.tel.alt") is not None
    assert ValueGuards(zero_invalid=False).check(M1, 0.0, 0.0, "t1.ota.m1_temp") is None


def test_a_value_unchanged_for_more_than_an_hour_is_stale():
    g = ValueGuards()
    src = "t1.ota.m1_temp"
    assert g.check(M1, 9.5, 0.0, src) is None
    assert g.check(M1, 9.5, 3500.0, src) is None
    assert "stale" in g.check(M1, 9.5, 3700.0, src)
    assert g.check(M1, 9.4, 3800.0, src) is None  # it changed: believed again
    # A registry listener's observations count as changes too.
    g.observe(src, 9.3, 7000.0)
    assert g.check(M1, 9.3, 7100.0, src) is None


def test_sin_alt_must_be_within_0_and_1():
    g = ValueGuards()
    assert g.check(SIN, -5.0, 0.0, "t1.tel.alt") is not None
    assert g.check(SIN, 45.0, 0.0, "t1.tel.alt") is None


def test_clean_reports_why():
    vals, bad = ValueGuards().clean(
        {SIN: 45.0, M1: 0.0, "x.temp": None}, 0.0, {SIN: "t1.tel.alt", M1: "t1.ota.m1_temp"}
    )
    assert vals[SIN] == 45.0 and vals[M1] is None and vals["x.temp"] is None
    assert set(bad) == {M1}


# -- sigma --------------------------------------------------------------------------------


def test_sigma_adds_its_terms_in_quadrature():
    s = SigmaModel(100.0, 150.0, 600.0, 60.0)
    assert s.sigma(0.0, 0.0, 0.0) == pytest.approx(100.0)
    expect = math.sqrt(100**2 + (150 * 0.5) ** 2 + (600 * 0.1) ** 2 + (60 * 2.0) ** 2)
    assert s.sigma(0.5, -0.1, 2.0) == pytest.approx(expect)


def test_sigma_is_infinite_when_a_needed_value_is_invalid():
    s = SigmaModel(100.0, 49.0, 188.0, 60.0)
    assert s.sigma(0.1, None, 1.0) == math.inf
    assert s.sigma(0.1, 0.1, None) == math.inf
    # A zero coefficient needs no value (the default per_m1 is 0).
    assert math.isfinite(SigmaModel().sigma(0.1, 0.1, None))


def test_the_shipped_sigma_defaults():
    s = SigmaModel()
    assert (s.s0, s.per_hour, s.per_sinalt, s.per_m1) == (100.0, 49.0, 188.0, 0.0)


# -- the decision -------------------------------------------------------------------------


def predictor(**kw):
    kw.setdefault("models", {"t1": MODEL})
    return FauFocusPredictor(**kw)


def anchored(p, t=0.0, port="fau", focus=24000.0, values=None):
    values = values or {SIN: alt_for(0.8), M1: 10.0}
    assert p.measured("t1", port, {"success": True, "focus": focus}, values, t)
    return values


def decide(p, t, port="fau", values=None, focuser=24000.0):
    values = values or {SIN: alt_for(0.8), M1: 10.0}
    return p.decide("t1", port, values, focuser, t)


def test_no_anchor_forces_a_measurement():
    d = decide(predictor(), 0.0)
    assert not d.would_skip and d.reasons == ["no_anchor"] and d.predicted is None


def test_a_good_anchor_can_be_skipped():
    p = predictor()
    anchored(p)
    d = decide(p, 600.0, values={SIN: alt_for(0.85), M1: 9.5})
    assert d.would_skip and d.reasons == []
    assert d.predicted == pytest.approx(24000.0 + 635 * 0.05 - 82 * -0.5)
    assert d.sigma < 150.0
    ev = d.event()
    assert set(ev) == {"telescope", "would_skip", "reasons", "predicted", "sigma", "inputs"}
    assert ev["inputs"]["anchor"]["focus"] == 24000.0


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"port": "imager"}, "port_changed"),
        ({"focuser": 24100.0}, "focuser_moved"),
        ({"focuser": None}, "focuser_unread"),
        ({"t": 5500.0}, "anchor_too_old"),
    ],
)
def test_each_forced_measure_condition(change, reason):
    p = predictor(max_idle=1e9, max_sigma=1e9)
    anchored(p)
    d = decide(
        p,
        change.get("t", 600.0),
        port=change.get("port", "fau"),
        focuser=change.get("focuser", 24000.0),
    )
    assert reason in d.reasons and not d.would_skip


def test_a_failed_or_rejected_run_forces_the_next():
    p = predictor()
    anchored(p)
    p.measured("t1", "fau", {"success": False}, {}, 300.0)
    assert "last_failed" in decide(p, 600.0).reasons
    anchored(p, 700.0)
    assert decide(p, 800.0).would_skip
    # A measurement marked rejected does not re-anchor, and forces the next.
    assert not p.measured(
        "t1", "fau", {"success": True, "focus": 23000.0, "accepted": False}, {}, 900.0
    )
    assert p.state("t1").anchor.focus == 24000.0
    assert "last_failed" in decide(p, 1000.0).reasons


def test_an_idle_telescope_must_measure():
    p = predictor(max_idle=1800.0)
    anchored(p)
    assert decide(p, 100.0).would_skip
    assert "idle" in decide(p, 2000.0).reasons


def test_a_large_sigma_forces_a_measurement():
    p = predictor(max_sigma=150.0)
    anchored(p)
    d = decide(p, 600.0, values={SIN: alt_for(0.1), M1: 10.0})  # d sin alt -0.7
    assert "sigma" in d.reasons and d.sigma > 150.0


def test_an_invalid_value_makes_sigma_infinite_and_forces():
    p = predictor()
    anchored(p)
    d = decide(p, 600.0, values={SIN: None, M1: 10.0})
    assert d.sigma == math.inf and "sigma" in d.reasons
    assert d.event()["sigma"] == "inf"


def test_the_consecutive_skip_cap():
    """At most fau_autofocus_max_consecutive_skips skips in a row; a
    measurement starts the count again."""
    p = predictor(max_consecutive_skips=2)
    anchored(p)
    assert decide(p, 100.0).would_skip
    assert decide(p, 200.0).would_skip
    d = decide(p, 300.0)
    assert d.reasons == ["max_consecutive_skips"]
    anchored(p, 310.0)
    assert decide(p, 400.0).would_skip
    # Off by one? the cap counts skips, not decisions: 0 never skips.
    q = predictor(max_consecutive_skips=0)
    anchored(q)
    assert decide(q, 100.0).reasons == ["max_consecutive_skips"]


def test_the_shipped_decision_defaults():
    p = FauFocusPredictor()
    assert (p.max_sigma, p.max_anchor_age, p.max_consecutive_skips) == (150.0, 5400.0, 2)
    assert p.focuser_tolerance == 50.0


def test_a_skip_never_moves_the_anchor_but_moves_where_the_focuser_was_left():
    p = predictor()
    anchored(p)
    d = decide(p, 100.0, values={SIN: alt_for(0.85), M1: 10.0})
    p.skipped("t1", d.predicted)
    assert p.state("t1").anchor.focus == 24000.0
    # The focuser is now at the prediction: that is not "moved".
    d2 = decide(p, 200.0, values={SIN: alt_for(0.85), M1: 10.0}, focuser=d.predicted)
    assert "focuser_moved" not in d2.reasons


# -- the sequencer ------------------------------------------------------------------------


class PredictingGuider(FocusingGuider):
    """A guider with a focuser: an autofocus leaves it at ``focus``; a
    predicted focus moves it there."""

    def __init__(self, timeline, scope, focus=24400.0):
        super().__init__(timeline, scope, result={"success": True, "focus": focus})
        self.position = 20000.0
        self.predicted: list[float] = []

    async def autofocus(self, **kw):
        res = await super().autofocus(**kw)
        self.position = res["focus"]
        return {**res, "focuser_position": self.position}

    async def focuser_position(self):
        return self.position

    async def focus_predicted(self, focus):
        self._log("focus_predicted")
        self.predicted.append(focus)
        self.position = focus
        return {"focuser_position": focus, "fiber_focus_offset": 0.0, "predicted": True}


def predict_rig(make_rig, tmp_path, n, seq=None, alts=None):
    plan = StaticPlan([spectrum_target(f"s{i}") for i in range(n)], ["t1", "t2"])
    rig = rv_rig(make_rig, tmp_path, plan, seq=seq)
    rig.guiders = []
    for name in ("t1", "t2"):
        g = PredictingGuider(rig.timeline, name)
        rig.sequencer.units[name].guider = g
        rig.guiders.append(g)
    alts = list(alts or [50.0, 51.0, 52.0, 53.0, 54.0, 55.0])
    calls = {"t1": 0, "t2": 0}

    def raw(tel):
        i = min(calls[tel], len(alts) - 1)
        calls[tel] += 1
        return {SIN: alts[i], M1: 10.0 - 0.1 * i, "{tel}.focuser.temperature": None}

    rig.sequencer._fau_raw_values = raw
    return rig


def by_tel(evs, tel):
    return [e for e in evs if e.detail.get("telescope") == tel]


async def test_shadow_mode_logs_the_decision_and_still_measures(make_rig, tmp_path):
    # (The rig may take a target's focus twice, a generation restarting:
    # the counts follow the decisions, not the targets.)
    rig = predict_rig(make_rig, tmp_path, 3)
    await run_to_end(rig)
    for g in rig.guiders:
        shadow = by_tel(events(rig, "fau_autofocus_shadow"), g.scope)
        assert len(shadow) >= 3 and g.focus_calls == len(shadow) and g.predicted == []
        assert [e.detail["would_skip"] for e in shadow] == [False] + [True] * (len(shadow) - 1)
        assert shadow[0].detail["reasons"] == ["no_anchor"]
        results = by_tel(events(rig, "fau_autofocus_shadow_result"), g.scope)
        assert len(results) == len(shadow) - 1
        for e in results:
            assert e.detail["measured"] == 24400.0 and e.detail["predicted"] == 24400.0
            assert e.detail["error"] == 0.0 and e.detail["would_skip"] is True
        # The values went to the guider (its FocusStore history).
        assert all(SIN in v for v in g.focus_values)
    assert events(rig, "fau_autofocus_skipped") == []
    assert len(rig.spec.science()) == 3


async def test_predict_mode_skips_moves_to_the_prediction_and_keeps_the_anchor(make_rig, tmp_path):
    rig = predict_rig(make_rig, tmp_path, 4, seq={"fau_autofocus_policy": "predict"})
    rig.sequencer.fau_focus.models["t1"] = MODEL
    await run_to_end(rig)
    g1 = rig.guiders[0]
    decisions = [
        e
        for e in rig.timeline.events(None, "seq")
        if e.what in ("fau_autofocus_forced", "fau_autofocus_skipped")
        and e.detail.get("telescope") == "t1"
    ]
    # Measure, skip, skip, then the skip cap forces a measurement.
    assert [e.what.rsplit("_", 1)[1] for e in decisions[:4]] == [
        "forced",
        "skipped",
        "skipped",
        "forced",
    ]
    assert decisions[0].detail["reasons"] == ["no_anchor"]
    assert decisions[3].detail["reasons"] == ["max_consecutive_skips"]
    assert all(e.detail["reason"] == "predicted" for e in decisions if e.what.endswith("skipped"))
    n_skip = sum(e.what.endswith("skipped") for e in decisions)
    assert g1.focus_calls == len(decisions) - n_skip and len(g1.predicted) == n_skip
    s50, s51, s52 = (math.sin(math.radians(a)) for a in (50.0, 51.0, 52.0))
    assert g1.predicted[0] == pytest.approx(24400.0 + 635 * (s51 - s50) - 82 * -0.1, abs=0.1)
    assert g1.predicted[1] == pytest.approx(24400.0 + 635 * (s52 - s50) - 82 * -0.2, abs=0.1)
    # Only the measurements re-anchored: the anchor is a measured focus, with
    # the values of the last measurement (never a prediction's).
    anchor = rig.sequencer.fau_focus.state("t1").anchor
    assert anchor.focus == 24400.0
    last = [e for e in decisions if e.what.endswith("forced")][-1]
    assert anchor.values[SIN] == pytest.approx(
        math.sin(math.radians(last.detail["inputs"]["values"][SIN]))
    )
    assert len(rig.spec.science()) == 4


async def test_predict_mode_measures_when_sigma_is_too_large(make_rig, tmp_path):
    rig = predict_rig(
        make_rig,
        tmp_path,
        3,
        seq={"fau_autofocus_policy": "predict", "fau_autofocus_max_sigma": 90.0},
    )
    await run_to_end(rig)
    for g in rig.guiders:
        forced = by_tel(events(rig, "fau_autofocus_forced"), g.scope)
        assert len(forced) >= 3 and g.focus_calls == len(forced) and g.predicted == []
        assert [e.detail["reasons"] for e in forced] == [["no_anchor"]] + [["sigma"]] * (
            len(forced) - 1
        )
    assert events(rig, "fau_autofocus_skipped") == []


async def test_a_failed_predicted_move_measures_instead(make_rig, tmp_path):
    rig = predict_rig(make_rig, tmp_path, 2, seq={"fau_autofocus_policy": "predict"})

    async def broken(focus):
        raise RuntimeError("focuser gone")

    for g in rig.guiders:
        g.focus_predicted = broken
    await run_to_end(rig)
    failed = events(rig, "fau_autofocus_predict_failed")
    assert failed and events(rig, "fau_autofocus_skipped") == []
    for g in rig.guiders:
        assert g.focus_calls == len(by_tel(events(rig, "fau_autofocus_forced"), g.scope)) + len(
            by_tel(failed, g.scope)
        )


def test_an_unknown_policy_is_refused(make_rig):
    with pytest.raises(ValueError, match="fau_autofocus_policy"):
        make_rig(telescopes=1, seq={"fau_autofocus_policy": "sometimes"})


# -- the drift monitor --------------------------------------------------------------------


def test_drift_monitor_reports_a_grown_star_once_per_interval():
    m = FocusDriftMonitor(ratio=1.3, window=300.0, interval=900.0, min_samples=5)
    t = 0.0
    for _ in range(300):  # 10 min at 2.0 px, every 2 s
        assert m.sample("t1", 2.0, t) is None
        t += 2.0
    hits = []
    for _ in range(600):  # 20 min at 3.0 px
        hit = m.sample("t1", 3.0, t)
        if hit is not None:
            hits.append((t, hit))
        t += 2.0
    assert len(hits) == 2  # once, then again after 900 s
    assert hits[1][0] - hits[0][0] >= 900.0
    h = hits[0][1]
    assert h["telescope"] == "t1" and h["baseline"] == 2.0 and h["ratio"] >= 1.3
    # Other telescopes have their own baseline.
    assert m.baseline("t2") is None


def test_drift_monitor_ignores_bad_samples_and_small_growth():
    m = FocusDriftMonitor(min_samples=3)
    for t in range(100):
        assert m.sample("t1", 2.0 if t % 2 else 2.4, float(t)) is None
    assert m.sample("t1", None, 101.0) is None
    assert m.sample("t1", float("nan"), 102.0) is None
    assert m.sample("t1", -1.0, 103.0) is None


async def test_the_sequencer_logs_focus_drift_from_the_guide_fwhm(make_rig):
    rig = make_rig(telescopes=1, seq={"focus_drift_window": 60.0})
    reg = rig.sequencer.registry
    rig.sequencer.focus_drift.min_samples = 3
    for _ in range(30):
        reg.publish("t1.guide_fwhm", 2.0, max_age=10.0)
    for _ in range(40):
        reg.publish("t1.guide_fwhm", 3.5, max_age=10.0)
    [e] = rig.timeline.events("focus_drift_suspected", "seq")
    assert e.detail["telescope"] == "t1" and e.detail["baseline"] == 2.0
    assert e.detail["ratio"] >= 1.3
