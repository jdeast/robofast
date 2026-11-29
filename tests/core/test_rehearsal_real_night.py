"""The hardware rehearsal's real night (robofast.testing.rehearsal;
docs/demo.md "A real night"): ``--requests`` (real request groups),
``--dispatch`` (production's dispatch plan), ``--az-window`` as a dispatch
constraint, ``--calibration`` (production's calibration plan, evening and
morning, under production's Sun conditions) and the invariant that a
rehearsal never takes a lamp or LED frame. No device: the night and the
sequencer runs are stood in for."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from robofast import sky
from robofast.dispatch import dispatch_from_config
from robofast.request_model import load_request_groups
from robofast.testing import rehearsal as reh

SITE = Path(__file__).resolve().parents[2] / "sites" / "minerva"
SHEET = Path(__file__).parent / "data" / "minerva_sheet"
#: 2026-11-29 16:00 MST: the Sun still up at Mt. Hopkins (sunset ~17:20 MST).
AFTERNOON = datetime(2026, 11, 29, 23, 0, tzinfo=UTC)
sky.offline_iers()


def _args(*extra: str, **kw) -> argparse.Namespace:
    ns = argparse.Namespace(
        i_know_the_enclosure_is_closed=True,
        telescope=["t1=127.0.0.1:11121/0", "t2=127.0.0.1:11131/0"],
        camera=["t1=127.0.0.1:11122/0", "t2=127.0.0.1:11132/0"],
        focuser=[],
        rotator=[],
        end_action="leave",
        az_window=[],
        duration=None,
        exptime=60.0,
        images=1,
        image_exptime=1.0,
        spectra=None,
        ignore_twilight=False,
        console_port=-1,
        kiwispec=None,
        catalog_guide=False,
        catalog_source=None,
        catalog_dir=None,
        requests=None,
        dispatch=None,
        calibration=None,
    )
    for k, v in kw.items():
        setattr(ns, k, v)
    return ns


def _write(path: Path, doc) -> Path:
    path.write_text(json.dumps(doc))
    return path


def _expose(gid: str, *, type_: str = "EXPOSE", filter: str | None = None, **request) -> dict:
    ic: dict = {"exposure_time": 42.0, "exposure_count": 3}
    if filter is not None:
        ic["optical_elements"] = {"filter": filter}
    if type_ in ("ARC", "LAMP_FLAT"):
        ic["optical_elements"] = {"lamp": "thar"}
    cfg = {
        "id": f"{gid}-c",
        "type": type_,
        "instrument_type": "imager",
        "target": {"type": "ICRS", "name": gid, "ra": 132.8, "dec": 11.8},
        "instrument_configs": [ic],
    }
    return {
        "id": gid,
        "ipp_value": 1.0,
        "observation_type": "NORMAL",
        "requests": [{"id": f"{gid}-r", "configurations": [cfg], **request}],
    }


# -- --requests ---------------------------------------------------------------------------


def test_the_example_requests_and_a_target_sheet_export_load(tmp_path):
    """Both request-file shapes: sites/minerva/requests.example.json and
    what ``target_sheet export`` writes."""
    from robofast.sites.minerva import target_sheet as ms

    example = reh.load_requests(SITE / "requests.example.json")
    assert len(example) == 12
    out = tmp_path / "requests.json"
    csvs = ["--csv", f"targets={SHEET / 'targets.csv'}", "--csv", f"bstars={SHEET / 'bstars.csv'}"]
    inst = ["--instrument", "spectrograph", "--no-offset-check"]
    assert ms.main(["export", *inst, *csvs, "-o", str(out)]) == 0
    exported = reh.load_requests(out)
    assert [g["id"] for g in exported][:1] == ["RV-SYN-ALPHA"]
    with pytest.raises(reh.RehearsalRefused, match="--requests"):
        reh.load_requests(_write(tmp_path / "bad.json", {"groups": [{"id": "x"}]}))
    with pytest.raises(reh.RehearsalRefused, match="--requests"):
        reh.load_requests(tmp_path / "missing.json")


def test_real_requests_keep_their_exposure_times_lose_filters_and_lamps():
    groups = [
        _expose("IMG", filter="rp"),
        _expose("ARC1", type_="ARC"),
        _expose("ONLY-T3", location={"telescope": "t3"}),
        *reh.load_requests(SITE / "requests.example.json")[:1],
    ]
    out, notes = reh.rehearsal_requests(groups, ["t1", "t2"])
    assert [g["id"] for g in out] == ["IMG", "ONLY-T3", "HD10700"]
    ic = out[0]["requests"][0]["configurations"][0]["instrument_configs"][0]
    assert ic == {"exposure_time": 42.0, "exposure_count": 3}  # own time, no filter
    spec = out[2]["requests"][0]["configurations"][0]["instrument_configs"][0]
    assert spec["exposure_time"] == 300.0 and spec["exposure_count"] == 3
    text = "\n".join(notes)
    assert "ARC1: skipped: ARC (lamp frames" in text
    assert "IMG-r: filter rp dropped" in text
    assert "ONLY-T3-r: only for t3" in text
    assert len([n for n in notes if "IMG-r" in n]) == 1  # once per request
    load_request_groups(groups)  # a valid request file, lamps included
    load_request_groups(out)  # still valid requests
    # The input is not changed.
    assert groups[0]["requests"][0]["configurations"][0]["instrument_configs"][0][
        "optical_elements"
    ] == {"filter": "rp"}


def test_requests_and_dispatch_from_the_command_line(tmp_path):
    reqs = _write(tmp_path / "r.json", {"groups": [_expose("IMG", filter="V")]})
    s = reh.settings_from_args(_args(requests=str(reqs)))
    assert s.real_night and s.duration is None and s.requests[0]["id"] == "IMG"
    # --dispatch alone: its own requests file, relative to it.
    d = json.loads((SITE / "dispatch.example.json").read_text())
    d["requests"] = "r.json"
    s = reh.settings_from_args(_args(dispatch=str(_write(tmp_path / "d.json", d))))
    assert s.requests[0]["id"] == "IMG" and s.dispatch["requests"] == str(reqs)
    # An invented rehearsal keeps its 2 h default; a given --duration bounds a real night.
    assert reh.settings_from_args(_args()).duration == 7200.0
    assert reh.settings_from_args(_args(requests=str(reqs), duration=600.0)).duration == 600.0
    with pytest.raises(reh.RehearsalRefused, match="--duration is needed"):
        reh.settings_from_args(_args(requests=str(reqs), ignore_twilight=True))


def test_the_dispatch_plan_is_productions_with_the_rehearsals_files(tmp_path):
    """``--dispatch``: production's limits and Sun/Moon rules; the state,
    ToO drop box and plan record are the rehearsal's; no filter, lamp or
    sequence; the --az-window is the telescope's dispatch azimuth window."""
    prod = json.loads((SITE / "dispatch.example.json").read_text())
    prod.update(state="/var/lib/robofast/dispatch/aqawan1.json", too_dropbox="/x/too")
    prod["min_moon_sep"] = 11
    reqs = _write(tmp_path / "r.json", {"groups": [_expose("IMG", filter="V")]})
    args = _args(
        requests=str(reqs),
        dispatch=str(_write(tmp_path / "d.json", prod)),
        az_window=["t2=117,264"],
    )
    settings = reh.settings_from_args(args)
    settings.start = datetime(2026, 11, 30, 7, 0, tzinfo=UTC)  # midnight MST
    night = reh.Rehearsal(tmp_path / "out", settings)
    entry, end = night._plan()
    out = tmp_path / "out"
    assert entry["state"] == str(out / "dispatch-state.json")
    assert entry["too_dropbox"] == str(out / "too-dropbox")
    assert entry["record"] == {"dir": str(out / "plans")}
    assert entry["min_moon_sep"] == 11 and entry["max_sun_alt"] == -12
    assert [g["id"] for g in entry["requests"]] == ["IMG"]
    assert entry["requests"][0]["requests"][0]["configurations"][0]["instrument_configs"] == [
        {"exposure_time": 42.0, "exposure_count": 3}
    ]
    t1, t2 = entry["telescopes"]["t1"], entry["telescopes"]["t2"]
    assert "filters" not in t1 and t1["lamps"] == [] and t1["sequences"] == []
    assert "min_az" not in t1
    assert (t2["min_az"], t2["max_az"]) == (117 + reh.AZ_MARGIN, 264 - reh.AZ_MARGIN)
    # The night ends at morning twilight (the plan's Sun limit), not after 2 h.
    assert end - settings.start > timedelta(hours=5)
    assert sky.sky_now(reh.MINERVA, end).sun_alt == pytest.approx(-12, abs=0.5)
    dispatch_from_config({k: v for k, v in entry.items() if k != "type"}, ["t1", "t2"], base=out)


async def test_an_az_window_sends_an_eastern_target_to_the_other_telescope(tmp_path):
    """The rehearsal's --az-window as the scheduler's constraint: a target
    east of T2's window goes to T1 (never refused by T2's guard); a western
    one may go to either."""
    when = datetime(2026, 11, 30, 7, 0, tzinfo=UTC)
    lst = sky.sky_now(reh.MINERVA, when).lst_hours

    def at(gid: str, ha: float) -> dict:
        g = _expose(gid)
        g["requests"][0]["configurations"][0]["target"].update(ra=(lst - ha) % 24 * 15, dec=10.0)
        g["requests"][0]["configurations"][0]["instrument_configs"] = [
            {"exposure_time": 60.0, "exposure_count": 1}
        ]
        return g

    reqs = _write(tmp_path / "r.json", {"groups": [at("EAST", -3.0), at("WEST", 2.5)]})
    settings = reh.settings_from_args(_args(requests=str(reqs), az_window=["t2=117,264"]))
    settings.start = when
    night = reh.Rehearsal(tmp_path / "out", settings)
    entry, _ = night._plan()
    d = dispatch_from_config(
        {k: v for k, v in entry.items() if k != "type"},
        ["t1", "t2"],
        base=tmp_path / "out",
        clock=lambda: when,
    )
    t2 = {c.request.id: c for c in d.evaluate("t2")}
    assert not t2["EAST-r"].ok and any("azimuth" in r for r in t2["EAST-r"].reasons)
    assert t2["WEST-r"].ok
    t1 = {c.request.id: c for c in d.evaluate("t1")}
    assert t1["EAST-r"].ok and t1["WEST-r"].ok


# -- --calibration ------------------------------------------------------------------------

#: Every spectrograph calibration kind, a sequence, camera biases and darks.
EVERYTHING = {
    "type": "calibration",
    "biases": 2,
    "darks": [[60, 1]],
    "spectrograph": [
        {"kind": "bias", "exptime": 0, "n": 2},
        {"kind": "thar", "exptime": 10, "n": 1},
        {"kind": "slitflat", "exptime": 1, "n": 1},
        {"kind": "fiberflat", "exptime": 5, "n": 1},
        {"kind": "dark", "exptime": 300, "n": 1},
    ],
    "sequences": ["lamp_on_and_expose"],
    "spectrograph_telescope": "t4",
}


def test_a_rehearsal_never_takes_a_lamp_or_led_frame():
    """The invariant: whatever the calibration plan asks, only dark frames
    (camera biases and darks, spectrograph bias and dark); the rest is
    skipped with a log line each."""
    entry, notes = reh.rehearsal_calibration(EVERYTHING, ["t1", "t2"])
    assert [f["kind"] for f in entry["spectrograph"]] == ["bias", "dark"]
    assert "sequences" not in entry and "spectrograph_telescope" not in entry
    assert (entry["biases"], entry["darks"]) == (2, [[60, 1]])
    text = "\n".join(notes)
    for kind, why in (("thar", "lamp"), ("fiberflat", "lamp"), ("slitflat", "slit-flat LED")):
        assert f"spectrograph {kind} frames skipped ({'a ' if why == 'lamp' else 'the '}{why}" in (
            text
        )
    assert "sequences skipped" in text and "spectrograph_telescope t4" in text
    # The production example is already dark frames only: unchanged.
    example = json.loads((SITE / "calibration.example.json").read_text())
    entry, notes = reh.rehearsal_calibration(example, ["t1"])
    assert notes == [] and entry["spectrograph"] == example["spectrograph"]
    # Lamps and sequences are never possible in the night's dispatch plan either
    # (test_the_dispatch_plan_is_productions_with_the_rehearsals_files).
    from robofast.plan import CalibrationPlan

    CalibrationPlan(["t1", "t2"], **{k: v for k, v in entry.items() if k != "type"})


def test_the_calibration_file_is_checked(tmp_path):
    with pytest.raises(reh.RehearsalRefused, match="not a calibration plan"):
        reh.load_calibration(_write(tmp_path / "c.json", {"type": "dispatch"}))
    with pytest.raises(reh.RehearsalRefused, match="unknown keys"):
        reh.load_calibration(_write(tmp_path / "c.json", {"type": "calibration", "lamps": 1}))
    s = reh.settings_from_args(_args(calibration=str(SITE / "calibration.example.json")))
    assert s.real_night and s.duration is None and s.requests is None


class _Staged(reh.Rehearsal):
    """The real night's order without devices: the sequencer runs and the
    night are recorded, not run; the night ``night_hours`` long."""

    night_hours = 14.0

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.order: list[tuple[str, datetime, dict | None]] = []

    def _build(self, tag, plan_entry, plan=None):
        self.order.append((tag, self.clock(), plan_entry))
        return tag

    async def _run(self, seq, timeout):
        assert timeout > 0

    async def _night(self):
        self.order.append(("night", self.clock(), None))
        self.set_clock(self.clock() + timedelta(hours=self.night_hours), self.r.scale)


async def test_calibrations_before_and_after_the_night_as_production(tmp_path):
    cal = _write(tmp_path / "cal.json", EVERYTHING)
    settings = reh.settings_from_args(_args(calibration=str(cal)))
    settings.start, settings.scale = AFTERNOON, 3600.0
    night = _Staged(tmp_path / "out", settings)
    night.aqawan_sim = type("A", (), {"log": []})()
    night.kiwi_sim = None
    await night.run()
    tags = [t for t, _, _ in night.order]
    assert tags == ["evening", "night", "morning"]
    (_, t_eve, eve), (_, t_night, _), (_, t_morn, morn) = night.order
    assert sky.sky_now(reh.MINERVA, t_eve).sun_alt > 0
    # The night starts at Sun -6 (production's wait), not at once.
    assert sky.sky_now(reh.MINERVA, t_night).sun_alt == pytest.approx(-6, abs=0.5)
    assert sky.sky_now(reh.MINERVA, t_morn).sun_alt > -12
    for entry in (eve, morn):  # dark frames only
        assert [f["kind"] for f in entry["spectrograph"]] == ["bias", "dark"]
    assert night.outcome.calibrations == {"evening": "done", "morning": "done"}
    assert reh.calibration_problems(night.outcome) == []


async def test_calibrations_are_skipped_under_productions_sun_conditions(tmp_path):
    """Launched after sunset: no evening calibrations; a night stopped
    before dawn (here by --duration): no morning ones."""
    cal = _write(tmp_path / "cal.json", EVERYTHING)
    settings = reh.settings_from_args(_args(calibration=str(cal), duration=3600.0))
    settings.start, settings.scale = datetime(2026, 11, 30, 3, 0, tzinfo=UTC), 3600.0
    night = _Staged(tmp_path / "out", settings)
    night.night_hours = 1.0
    night.aqawan_sim = type("A", (), {"log": []})()
    night.kiwi_sim = None
    await night.run()
    assert [t for t, _, _ in night.order] == ["night"]
    cals = night.outcome.calibrations
    assert cals["evening"].startswith("skipped: the Sun at") and "not above 0" in cals["evening"]
    assert cals["morning"].startswith("skipped") and "not above -12" in cals["morning"]


async def test_a_failed_evening_calibration_does_not_stop_the_night(tmp_path):
    cal = _write(tmp_path / "cal.json", EVERYTHING)
    settings = reh.settings_from_args(_args(calibration=str(cal)))
    settings.start, settings.scale = AFTERNOON, 3600.0

    class Failing(_Staged):
        async def _run(self, seq, timeout):
            if seq == "evening":
                raise RuntimeError("camera gone")

    night = Failing(tmp_path / "out", settings)
    night.aqawan_sim = type("A", (), {"log": []})()
    night.kiwi_sim = None
    await night.run()
    assert [t for t, _, _ in night.order] == ["evening", "night", "morning"]
    assert night.outcome.calibrations["evening"].startswith("failed")
    assert any("evening calibrations failed" in e for e in night.outcome.errors)
    assert "evening calibrations failed" in reh.calibration_problems(night.outcome)[0]


def test_the_command_line_has_the_real_night_flags(capsys):
    with pytest.raises(SystemExit):
        reh.main(["--help"])
    text = capsys.readouterr().out
    for flag in ("--requests", "--dispatch", "--calibration", "--duration"):
        assert flag in text


async def test_a_calibration_run_cut_short_by_its_bound_is_a_failure(tmp_path):
    cal = _write(tmp_path / "cal.json", EVERYTHING)
    settings = reh.settings_from_args(_args(calibration=str(cal)))
    settings.start, settings.scale = AFTERNOON, 3600.0

    class Slow(_Staged):
        async def _run(self, seq, timeout):
            if seq == "morning":  # as SimulatedNight._run on its bound
                self.outcome.errors.append(f"sequencer run morning still running after {timeout} s")

    night = Slow(tmp_path / "out", settings)
    night.aqawan_sim = type("A", (), {"log": []})()
    night.kiwi_sim = None
    await night.run()
    assert night.outcome.calibrations["evening"] == "done"
    assert night.outcome.calibrations["morning"].startswith("failed: sequencer run morning")
