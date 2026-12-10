"""Every file in ``sites/minerva`` loads through the loader that reads it in
production, and the values copied from minerva-control's ``config/*.ini``
agree with the reference catalog ``sites/minerva/instruments.json`` (see
``sites/minerva/README.md``), so a typo or a schema change fails here."""

from __future__ import annotations

import contextlib
import json
import math
import re
import shutil
from pathlib import Path

import numpy as np
import pytest

from robofast import config as enclosure_config
from robofast.autofocus import AutofocusSetup
from robofast.autofocus_plan import TriggerConfig
from robofast.devices.kiwispec_service import KiwiSpecConfig
from robofast.fits_writer import Optics
from robofast.guider.base import HardwareNotAllowed, RealClock
from robofast.guider.calibration import Calibration, sky_matrix
from robofast.guider.loop import GuideConfig
from robofast.guider.service import GuiderServiceConfig, build_parts
from robofast.imaging import ImagingConfig
from robofast.plan import plan_from_config
from robofast.request_model import load_request_groups
from robofast.sequencer_service import build, load_plan
from robofast.sites.minerva.guider_calibration import from_sx_legacy
from robofast.sites.minerva.legacy_csv import from_legacy_csv
from robofast.supervisor_service import build as build_supervisor
from robofast.timeline import Timeline
from robofast.weather_bridge import build_sources, parse_config
from robofast.weather_bridge import load_config as load_weather
from tests.core.skydata import sky_dir

SITE = Path(__file__).resolve().parents[2] / "sites" / "minerva"
ARCSEC_PER_RAD = 206264.806

#: Every file and the test that loads it (a new file must be added here).
COVERED = {
    "README.md",
    "allsky",
    "aqawan1.json",
    "remote",
    "autofocus.example.json",
    "calibration.example.json",
    "console.example.json",
    "dispatch.example.json",
    "guider_t1.example.json",
    "guider_t2.example.json",
    "instruments.json",
    "kiwispec.example.json",
    "kiwispec_aux.example.json",
    "request_api.example.json",
    "requests.example.json",
    "alerts.example.json",
    "sky.example.json",
    "target_sheet.example.json",
    "targets.example.json",
    "throughput.example.json",
    "too.example.json",
    "weather.yaml",
}


def _json(name: str) -> dict:
    return json.loads((SITE / name).read_text())


@pytest.fixture(scope="module")
def catalog() -> dict:
    return _json("instruments.json")


def test_every_site_file_is_covered():
    assert {p.name for p in SITE.iterdir()} == COVERED


def test_allsky_cameras_models_and_watcher_load():
    """sites/minerva/allsky: the cameras, each fitted model and its static
    mask; the weather config's allsky section through the watcher's loader
    (both cameras listed)."""
    from robofast.allsky import cameras, watch
    from robofast.allsky.model import CameraModel

    specs = cameras.load_cameras(SITE / "allsky")
    assert set(specs) == {"mmto", "ridge", "mmto-png"}
    for spec in specs.values():
        lat, lon, _ = spec.site
        assert 31.6 < lat < 31.7 and -110.9 < lon < -110.8
    for path in sorted((SITE / "allsky").glob("*.json")):
        m = CameraModel.load(path)
        assert m.camera in specs, path.name
        assert (SITE / "allsky" / m.sky["static_mask"]).is_file(), path.name
        assert m.meta["fit"]["median_px"] < 0.6, path.name
    cfg = watch.load_config(SITE / "weather.yaml")
    assert cfg.models == (SITE / "allsky").resolve()
    assert set(cfg.cameras) == {"mmto", "ridge"} and cfg.fetch is False
    assert set(cfg.cameras) <= set(specs)


def test_no_addresses_or_credentials():
    """Only loopback placeholders; no LAN addresses, hostnames of site
    devices, or credentials (the weather pages' public URLs excepted)."""
    for path in (p for p in SITE.rglob("*") if p.is_file() and p.suffix != ".png"):
        name = path.relative_to(SITE)
        text = path.read_text()
        for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
            assert ip == "127.0.0.1", f"{name}: {ip}"
        assert not re.search(r"(?i)\b(password|passwd|community)\s*[:=]", text), name


# -- each file through its loader ---------------------------------------------------------


async def test_enclosure_config_builds_both_services():
    config = enclosure_config.load_config(SITE / "aqawan1.json")
    assert sorted(enclosure_config.telescopes(config)) == ["t1", "t2"]
    build_supervisor(config, Timeline())
    seq, remote = build(config, Timeline(), base=SITE)
    try:
        assert sorted(seq.units) == ["t1", "t2"]
    finally:
        await remote.aclose()


async def test_cooling_is_each_cameras_own_config(catalog):
    """T1 (Andor) -50 C and T2 (Apogee) +5 C, legacy SETTEMP, tolerance
    0.75 C = legacy MAXTEMPERROR, in the camera's own config
    (docs/cooling.md); the catalog does not repeat them (one copy)."""
    config = enclosure_config.load_config(SITE / "aqawan1.json")
    tels = config["telescopes"]
    expect = {"t1": -50.0, "t2": 5.0}
    for name, setpoint in expect.items():
        assert "cooling" not in tels[name]
        _, cooling = enclosure_config.camera_entry(name, tels[name])
        assert (cooling["setpoint"], cooling["tolerance"]) == (setpoint, 0.75)
        imager = catalog["telescopes"][name]["imager"]
        assert "setpoint" not in imager and "max_temp_error" not in imager
    seq, remote = build(config, Timeline(), base=SITE)
    try:
        for name, setpoint in expect.items():
            c = seq.units[name].cooling
            assert c is not None and (c.config.setpoint, c.config.tolerance) == (setpoint, 0.75)
    finally:
        await remote.aclose()
    # T3 and T4 are in no enclosure config: the catalog keeps theirs.
    for name in ("t3", "t4"):
        assert catalog["telescopes"][name]["imager"]["max_temp_error"] == 0.75


async def test_autofocus_example_merges_into_the_enclosure_config(tmp_path):
    config = enclosure_config.load_config(SITE / "aqawan1.json")
    af = _json("autofocus.example.json")
    for name, entry in af["telescopes"].items():
        config["telescopes"][name].update(entry)
        # the store paths are absolute (/var/lib/robofast): keep the test local
        config["telescopes"][name]["autofocus"]["store"] = str(tmp_path / f"focus_{name}.json")
    config["autofocus_triggers"] = af["autofocus_triggers"]
    seq, remote = build(config, Timeline(), base=tmp_path)
    try:
        assert all(seq.units[n].autofocus is not None for n in ("t1", "t2"))
    finally:
        await remote.aclose()
    TriggerConfig.from_dict(af["autofocus_triggers"])


async def test_plans_load(tmp_path):
    for name in ("dispatch.example.json", "requests.example.json"):
        shutil.copy(SITE / name, tmp_path / name)
    plan = load_plan(tmp_path / "dispatch.example.json", ["t1", "t2"])
    assert plan is not None
    # The dispatch scheduler refuses a lamp calibration, with the reason.
    lamp = json.loads((SITE / "requests.example.json").read_text())["groups"][0]
    lamp = {**lamp, "id": "ARC1"}
    lamp["requests"][0]["configurations"][0]["type"] = "ARC"
    with pytest.raises(ValueError, match=r"optical_elements\.lamp"):
        await plan.submit(lamp)
    plan = load_plan(SITE / "calibration.example.json", ["t1", "t2"])
    first = await plan.peek("t1")
    assert first.kind == "spectrograph_calibration" and first.calibration[0]["kind"] == "bias"
    assert (await plan.peek("t2")).name == "bias"
    # KiwiSpec is iodine only (JDE 2026-10-31): biases and darks, no lamps;
    # slit flats only once the LED is confirmed.
    assert {f["kind"] for f in first.calibration} == {"bias", "dark"}
    load_plan(SITE / "targets.example.json", ["t1", "t2"])
    plan_from_config(_json("aqawan1.json")["plan"], ["t1", "t2"])
    load_request_groups(SITE / "requests.example.json")
    load_request_groups([_json("too.example.json")])


def test_alerts_config_loads():
    from robofast.alerts.service import AlertsConfig

    cfg = AlertsConfig.from_dict(_json("alerts.example.json"))
    assert len(cfg.rules) == 6
    # KMTNet is opt-in: its data are proprietary until its yearly release.
    assert sorted(cfg.sources) == ["gcn", "moa", "ogle", "tns", "tocp"]
    assert cfg.scopes() == ["too", "submit"]  # OGLE and MOA are followed by cadence


def test_request_api_config_loads(tmp_path):
    from robofast.request_api import build_enclosures, load_api_config

    for name in ("aqawan1.json", "dispatch.example.json", "requests.example.json"):
        shutil.copy(SITE / name, tmp_path / name)
    cfg = _json("request_api.example.json")
    cfg["tokens"] = str(tmp_path / "tokens.json")
    cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    (tmp_path / "api.json").write_text(json.dumps(cfg))
    _, spec, base = load_api_config(tmp_path / "api.json")
    enc = build_enclosures(spec, base)["aqawan1"]
    assert enc.telescopes == ["t1", "t2"]
    # MINERVA's advice for a lamp calibration is MINERVA's own config, not
    # core's: other sites' enclosures do not carry it.
    assert "iodine" in enc.help["no_lamps"]
    for other in ("mearth_south/mearth_south.json", "flwo60/flwo60.json"):
        assert "iodine" not in json.dumps(json.loads((SITE.parent / other).read_text()))


def test_console_config_loads(tmp_path):
    from robofast.console.server import build_enclosures, load_console_config

    for name in ("aqawan1.json", "dispatch.example.json", "requests.example.json"):
        shutil.copy(SITE / name, tmp_path / name)
    cfg = _json("console.example.json")
    for key in ("tokens", "audit_log", "acks"):
        cfg[key] = str(tmp_path / f"{key}.json")
    (tmp_path / "console.json").write_text(json.dumps(cfg))
    config, spec, base = load_console_config(tmp_path / "console.json")
    enc = build_enclosures(spec, base)["aqawan1"]
    assert enc.telescopes == ["t1", "t2"] and enc.requests is not None
    assert enc.spectrograph_url == "http://127.0.0.1:8130"
    assert enc.weather_url == "http://127.0.0.1:11111"  # the safety monitor's server
    assert config.listen.startswith("127.0.0.1:")


def test_weather_config_loads():
    cfg = parse_config(load_weather(SITE / "weather.yaml"))
    assert build_sources(cfg)


def test_kiwispec_config_loads():
    cfg = KiwiSpecConfig.from_dict(_json("kiwispec.example.json"))
    assert not cfg.allow_hardware
    # Moved by name; the live server's positions are authoritative (README).
    assert cfg.stage_positions == {}


def test_kiwispec_aux_config_loads():
    """The aux devices' server (docs/kiwispec_aux.md): placeholders for the
    bridge, the live server's stage positions, and the stage's scale left
    unconfirmed (moves refused until it is)."""
    from robofast.devices.kiwispec_aux_server import KiwiSpecAuxConfig

    cfg = KiwiSpecAuxConfig.from_dict(_json("kiwispec_aux.example.json"))
    assert not cfg.allow_hardware
    assert cfg.stage is not None and cfg.stage.counts_per_mm is None
    assert cfg.stage.positions == {"in": 11.0, "flat": 68.0, "out": 102.0}
    assert cfg.heater is not None
    assert cfg.heater.setpoint_min < 55.0 < cfg.heater.setpoint_max


@pytest.mark.parametrize("tel", ["t1", "t2"])
def test_guider_config_loads_locked(tel):
    raw = _json(f"guider_{tel}.example.json")
    cfg = GuiderServiceConfig.from_dict(raw)
    assert not cfg.allow_hardware and cfg.scope == tel and cfg.tiptilt is None
    GuideConfig.from_dict({"scope": cfg.scope, **cfg.guide})
    for role, seed in raw["_legacy_seed_calibrations"].items():
        Calibration.from_dict({"device": role, "port": cfg.port, **seed})
    # The hardware gate refuses the real parts (at construction or at first
    # use); each part's spec is complete (no KeyError or ValueError first).
    with pytest.raises(HardwareNotAllowed):
        build_parts(cfg, allowed=False, clock=RealClock())
    parts = {"camera": raw["camera"], "mount": raw["mount"]}
    if "_tiptilt_uncommissioned" in raw:  # the AO block, once renamed for commissioning
        parts["tiptilt"] = raw["_tiptilt_uncommissioned"]
    sim = {"camera": {"kind": "sim"}, "mount": None, "tiptilt": None}
    for key, spec in parts.items():
        one = GuiderServiceConfig.from_dict({**raw, **sim, key: spec})
        with contextlib.suppress(HardwareNotAllowed):
            build_parts(one, allowed=False, clock=RealClock())
    assert (
        build_parts(
            GuiderServiceConfig.from_dict({**raw, **sim}), allowed=False, clock=RealClock()
        ).backlight
        is not None
    )


# -- the copies agree with instruments.json ------------------------------------------------


def test_catalog_is_self_consistent(catalog):
    for name, t in catalog["telescopes"].items():
        assert name in catalog["enclosures"][t["enclosure"]]["telescopes"]
        assert t["enabled"] == (name in ("t1", "t2"))
        assert sorted(t["ports"].values()) == [1, 2]
        assert t["imager"]["port"] == t["ports"]["imager"]
        assert t["fau"]["port"] == t["ports"]["fau"]
        assert set(t["rotator_offset"]) == {"1", "2"}
        for cam in ("imager", "fau"):
            c = t[cam]
            # pixel size and plate scale agree through the focal length (0.5%)
            derived = c["pixel_size"] * 1e-3 / t["focal_length"] * ARCSEC_PER_RAD
            assert derived == pytest.approx(c["plate_scale"], rel=5e-3), (name, cam)
            nx, ny = c["detector"]
            for x, y in [c.get("fiber", (0, 0)), c.get("center", (0, 0))]:
                assert 0 <= x < nx and 0 <= y < ny
        f = t["focus"]
        for port in ("1", "2"):
            assert 0 < f["min"][port] < f["default"][port] <= f["max"][port]
        Optics.from_dict(
            {k: t["imager"][k] for k in ("plate_scale", "position_angle", "flip")}
            | {"aperture": t["aperture"], "focal_length": t["focal_length"]}
        )


def test_site_agrees(catalog):
    site = catalog["site"]
    weather = load_weather(SITE / "weather.yaml")["site"]
    for other in (
        _json("aqawan1.json")["site"],
        _json("dispatch.example.json")["site"],
        weather,
    ):
        for key in ("latitude", "longitude", "elevation"):
            assert other[key] == site[key], key


def test_enclosure_optics_agree(catalog):
    images = ImagingConfig.from_dict(_json("aqawan1.json")["images"])
    for name, optics in images.telescopes.items():
        t = catalog["telescopes"][name]
        assert t["enabled"]
        assert optics == {
            "plate_scale": t["imager"]["plate_scale"],
            "position_angle": t["imager"]["position_angle"],
            "flip": t["imager"]["flip"],
            "aperture": t["aperture"],
            "focal_length": t["focal_length"],
            # The legacy header's APTAREA (mm^2), as legacy wrote it: 700 mm squared.
            "area": 490000.0,
        }


def test_autofocus_agrees(catalog):
    af = _json("autofocus.example.json")
    for name, entry in af["telescopes"].items():
        t = catalog["telescopes"][name]
        setup = AutofocusSetup.from_dict(entry["autofocus"])
        ports = {v: k for k, v in t["ports"].items()}  # number -> name
        for number in ("1", "2"):
            port = ports[int(number)]
            cfg = setup.config_for(port, None)
            cam = t[port]
            assert cfg.optics.pixel_scale == cam["plate_scale"]
            assert cfg.optics.pixel_size == cam["pixel_size"]
            assert cfg.optics.f_ratio == pytest.approx(t["focal_length"] / t["aperture"], abs=0.02)
            assert cfg.min_position == t["focus"]["min"][number]
            assert cfg.max_position == t["focus"]["max"][number]
        model = t["focus"]["model"]
        assert setup.model.terms == {
            "{tel}.focuser.temperature": model["C0"],
            "sin:{tel}.tel.alt": model["C2"],
        }
        assert setup.model.reference == {
            "{tel}.focuser.temperature": model["T0"],
            "sin:{tel}.tel.alt": model["G0"],
        }


def test_dispatch_limits_agree(catalog):
    d = _json("dispatch.example.json")
    for name, limits in d["telescopes"].items():
        t = catalog["telescopes"][name]
        assert t["enabled"]
        assert (limits["min_alt"], limits["max_alt"]) == (t["min_alt"], t["max_alt"])
        assert limits["filters"] == list(t["imager"]["filters"])


@pytest.mark.parametrize("tel", ["t1", "t2"])
def test_guider_agrees(catalog, tel):
    raw = _json(f"guider_{tel}.example.json")
    fau = catalog["telescopes"][tel]["fau"]
    assert raw["guide"]["target"] == fau["fiber"]
    assert raw["guide"]["plate_scale"] == fau["plate_scale"]
    seeds = raw["_legacy_seed_calibrations"]
    expect = np.linalg.inv(sky_matrix(fau["plate_scale"], fau["rotangle"], 1))
    np.testing.assert_allclose(seeds["mount"]["matrix"], expect, atol=1e-6)
    tt = catalog["telescopes"][tel]["tiptilt"]
    if tt is None:
        assert "tiptilt" not in seeds
        return
    assert not tt["enabled"]
    seed = from_sx_legacy(tt["arcsec_per_step"], tt["rotoffset"], fau["plate_scale"])
    np.testing.assert_allclose(seeds["tiptilt"]["matrix"], seed.matrix, atol=1e-6)
    assert raw["_tiptilt_uncommissioned"]["limits"] == tt["limits"]
    assert raw["_tiptilt_uncommissioned"]["port"] == tt["serial_port"]


def test_kiwispec_agrees():
    deployed = KiwiSpecConfig.from_dict(
        json.loads((SITE.parents[1] / "deploy" / "kiwispec.example.json").read_text())
    )
    site = KiwiSpecConfig.from_dict(_json("kiwispec.example.json"))
    assert deployed.stage_positions == site.stage_positions
    assert math.isclose(site.heater_setpoint, 55.0)


def test_sky_config_loads():
    """sky.example.json: the vetting config (docs/sky.md), with T2's measured
    FAU zero point and the fiber's 98 %."""
    from robofast.vetting import Vetter

    cfg = _json("sky.example.json")
    cfg["catalog"] = {"cache_dir": str(sky_dir()), "fetch": False}
    v = Vetter.from_config(cfg)
    fau2 = v.port("t2", "fau")
    assert fau2 is not None and fau2.photometry.zp == 19.70
    assert fau2.fiber == tuple(_json("guider_t2.example.json")["guide"]["target"])
    assert v.port("t1", "fau").fiber == tuple(_json("guider_t1.example.json")["guide"]["target"])
    est = v.port("t1", "fau").photometry
    # The FAU sees 2 %; the fiber the other 98 %: 2.5 log10(49) mag brighter.
    fiber = est.with_fraction("beamsplitter", 0.98)
    assert fiber.zp - est.zp == pytest.approx(4.225, abs=1e-3)
    # The chain's estimate agrees with T2's measured zero point (at ~1 e-/ADU).
    assert abs(est.zp_estimated - 19.70) < 0.5


def test_throughput_config_loads():
    """throughput.example.json: the throughput monitor (docs/throughput.md),
    its expected zero points from sky.example.json's ports."""
    from robofast.throughput import ThroughputConfig

    cfg = ThroughputConfig.load(SITE / "throughput.example.json")
    assert cfg.store.is_absolute() and cfg.status is not None
    assert cfg.default_port == "imager" and cfg.fit_extinction
    # T2's FAU in ADU/s (gain 1): the chain's estimate, close to the measured 19.70.
    assert abs(cfg.expected_zp("t2", "fau", "ADU/s") - 19.70) < 0.5
    assert cfg.expected_zp("t1", "imager", "e-/s") is not None
    assert cfg.extinction_for("t2/fau/-") == 0.15
    console = _json("console.example.json")["enclosures"]["aqawan1"]
    assert console["throughput"] == str(cfg.status)


def test_target_sheet_config_loads():
    """target_sheet.example.json: the Google Sheet reader
    (robofast.sites.minerva.target_sheet; docs/minerva_sheet.md), with
    placeholders for the sheet keys and a key path outside the repository."""
    from robofast.sites.minerva.target_sheet import SheetConfig, _placeholder

    cfg = SheetConfig.load(SITE / "target_sheet.example.json")
    assert set(cfg.enabled()) == {"targets", "bstars"}
    assert cfg.key_file is not None and cfg.key_file.is_absolute()
    assert all(_placeholder(spec.sheet) for spec in cfg.lists.values())


# -- the legacy target CSV (request importer minerva.legacy_csv) ---------------------


def test_legacy_csv(tmp_path):
    # The columns minerva-control's targetlist.mkdict reads (units in
    # parentheses are stripped, as the legacy reader did).
    path = tmp_path / "targets.csv"
    path.write_text(
        "name,ra (hours),dec (deg),exptime (s),priority,seplimit,maxobs,active,vmag\n"
        "HD 1,1.5,20,300,5,7200,3,1,6.1\n"
        "HD 2,2.5,30,600,2,,,1,7.0\n"
        "HD 3,3.5,40,600,9,,,0,5.0\n"
    )
    groups = from_legacy_csv(path)
    assert [g.name for g in groups] == ["HD 1", "HD 2"]  # HD 3 is inactive
    r1, r2 = groups[0].requests[0], groups[1].requests[0]
    assert r1.cadence.min_interval == 7200 and r1.cadence.max_per_night == 3
    assert r2.cadence.min_interval == 3 * 3600 and r2.cadence.max_per_night == 2  # legacy defaults
    c = r1.configurations[0]
    assert (c.target.ra_hours, c.target.dec_deg, c.instrument) == (1.5, 20.0, "spectrograph")
    assert c.type == "SPECTRUM" and c.target.ra == 22.5
    assert groups[0].priority == 5
    assert groups[0].to_dict()["requests"][0]["extra_params"]["cadence"]["max_per_night"] == 3
    path.write_text("name,ra,dec,exptime,priority,active\nHD 1,1.5,95,300,5,1\n")
    with pytest.raises(ValueError, match=r"targets.csv:2: .*target.dec"):
        from_legacy_csv(path)
