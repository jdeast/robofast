"""The KiwiSpec raw frame's header: robofast's keywords, the site keyword
map (MINERVA: legacy minerva-control's), the read-only sources, the
object names and the night labels (robofast/devices/kiwispec_header.py,
docs/kiwispec.md "The header")."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx
import pytest
from astropy.io import fits

from robofast.clock import NightRule, geo_site
from robofast.devices import kiwispec_header as kh
from robofast.devices.kiwispec_flux import fau_flux
from robofast.devices.kiwispec_service import KiwiSpec, KiwiSpecServer, file_object
from robofast.devices.kiwispec_sim import KiwiSpecSim, SimConfig
from robofast.fits_writer import FrameStore
from tests.core.test_kiwispec import FAST, run_job, service_config

ROOT = Path(__file__).parents[2]
LEGACY = Path(__file__).parent / "data" / "kiwispec_legacy_keywords.txt"
MINERVA = json.loads((ROOT / "sites/minerva/kiwispec.example.json").read_text())
MST = ZoneInfo("America/Phoenix")

#: The robofast-only keywords a MINERVA frame may carry beyond legacy's
#: (docs/kiwispec.md, "The header").
ROBOFAST_ONLY = {
    "OBJECT",
    "FLUXMID",
    "EXPTERM",
    "FLUXSRC",
    "FAUFLUX",
    "FIBFEED",
    "SIMULATE",
    "TESTTYP",
    "I2FIXED",
    "MOONALT",
    # The enclosure controller's set point and averages (legacy logged
    # only its TEMPEnn sensors).
    "ENCSETP",
    "ENCTIN",
    "ENCTAIR",
    "ENCTOUT",
    *(f"TARGEPO{n}" for n in range(1, 5)),
    *(f"ROTOFF{n}" for n in range(1, 5)),
    # The star's offset from the fiber pixel (the guider's fiber_offset).
    *(f"XFIBOFF{n}" for n in range(1, 5)),
    *(f"YFIBOFF{n}" for n in range(1, 5)),
}


def legacy_keys() -> list[str]:
    return [
        line.split("\t", 1)[0]
        for line in LEGACY.read_text().splitlines()
        if line and not line.startswith("#")
    ]


# -- conversions and the keyword map ----------------------------------------------------


def test_conversions_give_legacy_formats():
    assert kh._deg_to_dms(31.680407) == "31:40:49.5"
    assert kh._deg_to_dms(-110.878977) == "-110:52:44.3"
    assert kh._hours_to_hms(23.960515) == "23 57 37.854"
    assert kh._hours_to_hms(-0.5) == "23 30 00.000"
    # legacy WINDSPD 7.0 mph = 3.129 m/s
    assert kh._mps_to_mph(3.12928) == 7.0


def test_keyword_map_is_checked():
    kmap = kh.parse_keyword_map(MINERVA["header"]["keyword_map"])
    assert kmap["SITEELEV"].name == "SITEALT" and kmap["HA{n}"].name == "HOURANG{n}"
    for bad in (
        {"WINDSPD": {"name": "WINDSPD", "convert": "furlongs"}},
        {"A": "X", "B": "X"},
        {"HA{n}": "HOURANG"},
        {"OBJECT": "MUCHTOOLONG"},
        {"OBJECT": {"nom": "X"}},
    ):
        with pytest.raises(ValueError):
            kh.parse_keyword_map(bad)


def test_map_renames_converts_and_drops():
    kmap = kh.parse_keyword_map(
        {
            "WINDSPD": {"name": "WINDSPD", "convert": "mps_to_mph"},
            "MOONSEP{n}": "MOONDIS{n}",
            "SITEELEV": "SITEALT",
            "FAUFLUX": None,
        }
    )
    h = {
        "WINDSPD": [4.4704, "Wind speed (m/s)"],
        "MOONSEP3": [12.5, "Distance between pointing and moon (deg)"],
        "SITEELEV": [2316.0, "Site Altitude (m)"],
        "FAUFLUX": [1.0, "x"],
        "OTHER": ["UNKNOWN", "kept"],
    }
    out = kh.apply_map(h, kmap)
    assert out["WINDSPD"] == [10.0, "Wind speed (mph)"]
    assert out["MOONDIS3"][0] == 12.5 and out["SITEALT"][0] == 2316.0
    assert "FAUFLUX" not in out and out["OTHER"] == ["UNKNOWN", "kept"]
    # UNKNOWN is never converted
    assert kh.apply_map({"WINDSPD": ["UNKNOWN", "c"]}, kmap)["WINDSPD"][0] == "UNKNOWN"


def test_no_map_is_robofast_names():
    h = json.loads(KiwiSpec._header(full_result(), kh.HeaderConfig()))
    assert "SITEELEV" in h and "SITEALT" not in h
    assert "WINDSPD" not in h  # no weather source configured, no keyword
    assert "MOONSEP1" in h and "HA1" in h and "LST" in h
    assert isinstance(h["SITELAT"][0], float)


# -- building the header -----------------------------------------------------------------


def snap(**over) -> dict:
    s = {
        "object": "HD 217014",
        "guide_state": "guiding",
        "fiber_x": 295.0574,
        "fiber_y": 222.8139,
        "ra_j2000": 344.3712,
        "dec_j2000": 20.7683,
        "alt": 66.03,
        "az": 242.66,
        "lst": 23.960515,
        "focuser": 19704.0,
        "rotator_mech": 207.017,
        "rotator_position": 164.0,
        "port": 2,
        "pointing_model": "T1.Port2.PXP",
        "m1_temp": 15.6,
        "m2_temp": 13.1,
        "ambient_temp": 13.0,
        "backplate_temp": 14.5,
        "fans_on": False,
        "aperture": 700.0,
        "area": 490000.0,
        "focal_length": 4560.0,
    }
    s.update(over)
    return s


def full_result(feeding=("T1", "T2", "T3", "T4"), snaps=None, sources=None, **over) -> dict:
    """A frame result as :meth:`KiwiSpec._take` makes it, with header inputs."""
    tels = ["T1", "T2", "T3", "T4"]
    target = {"ra": 344.3665905, "dec": 20.76883, "epoch": 2000.0, "pm_ra": 0.0}
    r = {
        "kind": "science",
        "object": "HD 217014",
        "ended_by": "time",
        "flux_source": "fau",
        "flux_record": "fau",
        "expmeter_counts": None,
        "fau_counts": 1234.5,
        "target_counts": None,
        "flux_midpoint_jd": 2458038.758,
        "flux_midpoints": {t: 2458038.758 for t in feeding},
        "iodine": {"mm": 3.0, "name": "in", "requested": "in"},
        "telescopes": list(feeding),
        "targets": {t: {"n": int(t[1]), **target} for t in feeding},
        "spec_pressure": 0.00173,
        "pump_pressure": 0.0016,
        "gain": 1.265,
        "read_noise": 3.63,
        "readout_mode": 3,
        "heater_temp": 55.0,
        "heater_setpoint": 55.0,
        "simulated": True,
        # The enclosure log's 12 sensors (8 ENC, 2 ENC3, 2 spare), as legacy's TEMPE01-12.
        "thermal_enclosure": {
            "setpoint": 25.0,
            "sensors": {"enc1_1": 21.1, "enc1_2": None}
            | {f"enc{i}_{j}": 20.0 for i in (2, 3) for j in (1, 2, 3, 4) if i < 3 or j < 3}
            | {"enc1_3": 19.0, "enc1_4": 19.5, "spare_1": None, "spare_2": None},
        },
        "header_inputs": {
            "telescopes": snaps if snaps is not None else {t: snap() for t in feeding},
            "configured": tels,
            "numbers": {t: int(t[1]) for t in tels},
            "sources": sources or {},
            "sky": {"sun_alt": -60.4, "moon_ra": 106.5, "moon_dec": 19.5, "moon_illum": 0.53},
            "site": {"latitude": 31.680407, "longitude": -110.878977, "elevation": 2316.0},
            "robover": "v1.2.3",
            "enclosure_labels": {"enc1_1": "ENC 1-1 Air top South corner"},
        },
    }
    r.update(over)
    return r


def minerva_config() -> kh.HeaderConfig:
    return kh.HeaderConfig.from_dict(MINERVA["header"])


def test_minerva_map_gives_every_legacy_keyword_and_format():
    cfg = minerva_config()
    sources = kh.Sources(cfg, lambda: datetime.now(UTC))._defaults()
    h = json.loads(KiwiSpec._header(full_result(sources=sources), cfg))
    have = set(h) | set(kh.SERVER_KEYWORDS)
    missing = [k for k in legacy_keys() if k not in have]
    assert not missing, missing
    extra = set(h) - set(legacy_keys()) - ROBOFAST_ONLY
    assert not extra, sorted(extra)
    # legacy formats and units
    assert h["SITELAT"] == ["31:40:49.5", "Site Latitude"]
    assert h["SITELONG"][0] == "-110:52:44.3" and h["SITEALT"][0] == 2316.0
    assert h["LST"][0] == "23 57 37.854"
    assert h["TELESCOP"][0] == "ALL" and h["OBSERVER"][0] == "MINERVA Robot"
    assert h["SWCREATE"] == ["SI2479E 2011-12-02", "Name of the software that created the image"]
    assert h["ROBOVER"][0] == "v1.2.3" and h["INSTRUME"][0] == "KiwiSpec"
    assert h["DETECTOR"][0] == "SI850" and h["FIBER"][0] == "4-legged"
    assert h["XPIXSZ"][0] == "UNKNOWN" and h["APTAREA"][0] == 490000.0
    assert h["MOONPHAS"][0] == 0.53 and h["PORT1"][0] == 2 and h["ROTPOS1"][0] == 207.017
    assert h["AMBTEMP1"] == [13.0, "Ambient Temp (C)"] and h["M3TEMP1"][0] == "UNKNOWN"
    assert h["TEMPE01"] == [21.1, "ENC 1-1 Air top South corner Temperature (C)"]
    assert h["TEMPE02"][0] == "NaN"
    for kw in ("ATM_PRES", "SFOCPOS", "SN", "SPECHMID", "WINDSPD", "AQSHUT11", "TEMPD4"):
        assert h[kw][0] == "UNKNOWN", kw


def test_object_names_are_verbatim_per_telescope():
    h = json.loads(KiwiSpec._header(full_result(), minerva_config()))
    assert h["OBJECT"][0] == "HD 217014"
    assert [h[f"OBJECT{n}"][0] for n in range(1, 5)] == ["HD 217014"] * 4


def test_faustat_states():
    snaps = {
        "T1": snap(guide_state="guiding"),
        "T2": snap(guide_state="lost"),
        "T3": {"guide_state": "dropped"},
    }
    r = full_result(feeding=("T1", "T2"), snaps=snaps)
    h = json.loads(KiwiSpec._header(r, kh.HeaderConfig()))
    assert h["FAUSTAT1"][0] == "GUIDING" and h["FAUSTAT2"][0] == "ACQUIRING"
    assert h["FAUSTAT3"][0] == "FAILED"  # requested, dropped out of the feed
    assert h["FAUSTAT4"][0] == "INACTIVE"  # configured, not feeding
    assert "OBJECT4" not in h and "TELRA3" not in h  # only FAUSTAT for those
    for state, want in (
        ("acquiring", "ACQUIRING"),
        ("locating", "ACQUIRING"),
        ("failed", "FAILED"),
        ("idle", "INACTIVE"),
        ("odd", "UNKNOWN"),
    ):
        r = full_result(feeding=("T1",), snaps={"T1": snap(guide_state=state)})
        assert json.loads(KiwiSpec._header(r))["FAUSTAT1"][0] == want
    r = full_result(feeding=("T1",), snaps={"T1": snap(guide_state=None)})
    assert json.loads(KiwiSpec._header(r))["FAUSTAT1"][0] == "UNKNOWN"


def test_fiber_offsets_and_defocus_per_telescope():
    """The fiber pixel (XFIBER), the star's offset from it (XFIBOFF) and the
    FAU fiber focus offset (DEFOCUS, mm); UNKNOWN when the guider gave none."""
    snaps = {
        "T1": snap(fiber_dx=0.5, fiber_dy=-1.25, defocus_mm=0.3, fiber_focus_offset=300.0),
        "T2": snap(),
    }
    r = full_result(feeding=("T1", "T2"), snaps=snaps)
    h = json.loads(KiwiSpec._header(r, kh.HeaderConfig()))
    assert h["XFIBER1"][0] == 295.0574 and h["YFIBER1"][0] == 222.8139
    assert h["XFIBOFF1"][0] == 0.5 and h["YFIBOFF1"][0] == -1.25
    assert h["DEFOCUS1"] == [0.3, "Intentional defocus (mm)"]
    assert h["XFIBOFF2"][0] == "UNKNOWN" and h["DEFOCUS2"][0] == "UNKNOWN"
    r = full_result(feeding=("T1",), snaps={"T1": snap(defocus_mm=0.0, fiber_dx=0.0)})
    h = json.loads(KiwiSpec._header(r, kh.HeaderConfig()))
    assert h["DEFOCUS1"][0] == 0.0 and h["XFIBOFF1"][0] == 0.0


def test_fluxmid_per_telescope():
    r = full_result(feeding=("T1", "T2"))
    r["flux_midpoints"] = {"T1": 2461000.25, "T2": None}
    h = json.loads(KiwiSpec._header(r))
    assert h["FLUXMID1"][0] == 2461000.25 and h["FLUXMID2"][0] == "UNKNOWN"
    assert h["FLUXMID"][0] == 2458038.758  # the whole fiber's, as before
    # MEXPFLUX's comment names the flux record's units
    r = full_result(target_counts=5e5)
    assert "FAU" in json.loads(KiwiSpec._header(r))["MEXPFLUX"][1]
    r = full_result(target_counts=5e5, flux_record="expmeter")
    assert "counts" in json.loads(KiwiSpec._header(r))["MEXPFLUX"][1]


def test_fau_flux_gives_each_telescope_its_own_midpoint():
    frames = {
        "T1": [(0.0, 1.0, 100.0), (1.0, 2.0, 100.0)],
        "T2": [(1.0, 2.0, 300.0)],
    }
    res = fau_flux(frames, 0.0, 2.0)
    assert res.telescopes["T1"]["midpoint"] == pytest.approx(1.0)
    assert res.telescopes["T2"]["midpoint"] == pytest.approx(1.5)


def test_missing_snapshot_values_are_unknown_and_the_header_never_fails():
    r = full_result(feeding=("T1",), snaps={"T1": {}})
    h = json.loads(KiwiSpec._header(r, minerva_config()))
    for kw in ("TELRA1", "ALT1", "AIRMASS1", "HOURANG1", "MOONDIS1", "PMODEL1", "LST", "APTDIA"):
        assert h[kw][0] == "UNKNOWN", kw
    assert h["OBJECT1"][0] == "HD 217014"


def test_request_snapshot_is_checked(caplog):
    tels = ["T1", "T2"]
    got = kh.parse_request(
        {"telescopes": {"T1": {"alt": 45.0, "alt2": 1, "object": 3, "fans_on": "yes"}}}, tels
    )
    assert got == {"T1": {"alt": 45.0}}
    for bad in ({"telescopes": {"T9": {}}}, {"x": 1}, [1], {"telescopes": {"T1": 1}}):
        with pytest.raises(ValueError):
            kh.parse_request(bad, tels)


def test_cards_fit_one_line():
    v, c = kh.fit_card("HD 217014", "x" * 80)
    assert len(f"OBJECT1 = '{v}'".ljust(30) + " / " + c) <= 80


# -- object names and file names ------------------------------------------------------


def test_file_object_keeps_legacy_names_and_makes_others_safe(caplog):
    assert file_object("HD217014") == "HD217014"
    with caplog.at_level(logging.WARNING):
        assert file_object("HD 217014") == "HD_217014"
    assert "not file-safe" in caplog.text


def test_minerva_example_requests_have_no_spaced_catalogue_names():
    text = (ROOT / "sites/minerva/requests.example.json").read_text()
    assert '"HD 217014"' not in text and '"name": "HD217014"' in text
    groups = json.loads(text)["groups"]
    assert groups
    for group in groups:
        for r in group.get("requests", []):
            for c in r.get("configurations", []):
                name = (c.get("target") or {}).get("name", "")
                assert file_object(name) == name, name


# -- read-only sources ------------------------------------------------------------------


class Fake(ThreadingHTTPServer):
    """A fake weather / Alpaca server recording every request."""

    def __init__(self, routes: dict) -> None:
        self.routes, self.requests = routes, []
        super().__init__(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.server_address[1]}"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _answer(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = parse_qs(self.rfile.read(n).decode()) if n else {}
        path = urlparse(self.path).path
        self.server.requests.append((self.command, path, {k: v[0] for k, v in body.items()}))
        value = self.server.routes.get((self.command, path))
        if callable(value):
            value = value(body)
        if value is None:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_PUT = _answer


def alpaca(value):
    return {"Value": value, "ErrorNumber": 0, "ErrorMessage": ""}


PAC = {
    "Shutter1": "OPEN",
    "Shutter2": "OPEN",
    "SWVersion": "7",
    "EnclHumidity": "13.2",
    "EntryDoor1": "CLOSED",
    "EntryDoor2": "CLOSED",
    "PanelDoor": "CLOSED",
    "Heartbeat": "52",
    "SystemUpTime": "14739645",
    "Fault": "FALSE",
    "Error": "TRUE",
    "PanelExhaustTemp": "106.1",
    "EnclTemp": "12.7",
    "EnclExhaustTemp": "106.1",
    "EnclIntakeTemp": "106.0",
    "LightsOn": "FALSE",
}


async def test_sources_read_and_only_ever_ask_for_status(tmp_path):
    now = datetime.now(UTC)
    weather = Fake(
        {
            ("GET", "/weather/status"): {
                "sources": {
                    "redis": {
                        "fresh": True,
                        "time": now.isoformat(),
                        "values": {"wind": 7.0, "temperature": 15.3, "pressure": 22.69},
                    },
                    "cloud": {"fresh": False, "values": {"mearth": -48.9}},
                }
            }
        }
    )
    dome = Fake(
        {
            ("GET", "/api/v1/dome/0/connected"): alpaca(False),
            ("PUT", "/api/v1/dome/0/connected"): alpaca(None),
            ("PUT", "/api/v1/dome/0/action"): alpaca(json.dumps({"raw": PAC})),
        }
    )
    outlets = [
        {"id": 0, "outlet": 3, "name": "pump", "on": True},
        {"id": 1, "outlet": 4, "name": "ledlamp", "on": False},
    ]
    pdu = Fake(
        {
            ("GET", "/api/v1/switch/0/connected"): alpaca(True),
            ("PUT", "/api/v1/switch/0/action"): alpaca(json.dumps(outlets)),
        }
    )
    night = tmp_path / f"n{now:%Y%m%d}"
    night.mkdir()
    stamp = now.strftime("%Y-%m-%d %H:%M:%S.%f")
    (night / "temp.A.1.log").write_text(f"x\n{stamp},25.0958,Echelle Side\n")
    (night / "temp.A.2.log").write_text(f"{stamp},None,Echelle Top\n")
    old = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S.%f")
    (night / "temp.B.1.log").write_text(f"{old},27.78,Iodine Cell\n")
    cfg = kh.HeaderConfig.from_dict(
        {
            "weather": {
                "url": f"http://{weather.address}/weather/status",
                "fields": {
                    "WINDSPD": {"from": "redis.wind", "unit": "mph"},
                    "AMBTEMP": {"from": "redis.temperature", "unit": "degC"},
                    "PRESSURE": {"from": "redis.pressure", "unit": "inHg"},
                    "WJD": {"from": "redis.@time"},
                    "MCLOUD": {"from": "cloud.mearth"},
                },
            },
            "aqawans": {"1": dome.address, "2": "127.0.0.1:1"},
            "pdu": {
                "PUMPON": {"address": pdu.address, "outlet": "pump"},
                "LEDLAMP": {"address": pdu.address, "outlet": "ledlamp"},
                "VENTVALV": {"address": pdu.address, "outlet": "ventvalve"},
            },
            "pt100": {"dir": str(tmp_path), "controllers": ["A", "B"], "channels": 2},
            "keyword_map": MINERVA["header"]["keyword_map"],
            "source_timeout": 5,
        }
    )
    try:
        got = await kh.Sources(cfg, lambda: now).read()
    finally:
        for s in (weather, dome, pdu):
            s.shutdown()
    assert got["WINDSPD"][0] == pytest.approx(3.12928, abs=1e-3)  # mph -> m/s
    assert got["PRESSURE"][0] == pytest.approx(768.37, abs=0.01)  # inHg -> hPa
    assert got["MCLOUD"][0] == "UNKNOWN"  # not fresh
    assert got["WJD"][0] == now.strftime("%Y-%m-%d %H:%M:%S.%f")
    assert got["AQSHUT11"][0] == "OPEN" and got["AQERROR1"][0] == "TRUE"
    assert got["HRTBEAT1"][0] == 52 and got["PANLTMP1"][0] == 106.1
    assert got["DOOR21"] == ("CLOSED", "Door 2 into aqawan state")
    assert got["AQSHUT12"][0] == "UNKNOWN"  # dome 2 unreachable
    assert got["PUMPON"][0] is True and got["LEDLAMP"][0] is False
    assert got["VENTVALV"][0] == "UNKNOWN"  # not on that PDU
    assert got["TEMPA1"] == (25.0958, "Echelle Side Temperature (C)")
    assert got["TEMPA2"][0] == "UNKNOWN"  # PT100.py logged None
    assert got["TEMPB1"][0] == "UNKNOWN"  # stale
    assert got["TEMPB2"][0] == "UNKNOWN"  # no file
    # Read only: GETs, Connected, and Action("Status") -- nothing else.
    for s in (dome, pdu):
        for verb, path, body in s.requests:
            member = path.rsplit("/", 1)[-1]
            assert member in ("connected", "action"), (verb, path)
            if member == "action":
                assert body.get("Action") == "Status" and verb == "PUT"
    # MINERVA's map gives legacy's units
    h = kh.apply_map({k: list(v) for k, v in got.items()}, cfg.keyword_map)
    assert h["WINDSPD"] == [7.0, "Wind Speed (mph)"]  # legacy comment
    assert h["OUTTEMP"][0] == 15.3


async def test_failing_sources_are_unknown_never_an_error(tmp_path, caplog):
    cfg = kh.HeaderConfig.from_dict(
        {
            "weather": {
                "url": "http://127.0.0.1:1/weather/status",
                "fields": {"WINDSPD": {"from": "redis.wind", "unit": "mph"}},
            },
            "aqawans": {"1": "127.0.0.1:1"},
            "pdu": {"PUMPON": {"address": "127.0.0.1:1", "outlet": "pump"}},
            "pt100": {"dir": str(tmp_path / "nowhere")},
            "source_timeout": 5,
        }
    )
    with caplog.at_level(logging.WARNING):
        got = await kh.Sources(cfg, lambda: datetime.now(UTC)).read()
    assert got["WINDSPD"][0] == "UNKNOWN" and got["AQTEMP1"][0] == "UNKNOWN"
    assert got["PUMPON"][0] == "UNKNOWN" and got["TEMPD4"][0] == "UNKNOWN"
    assert "UNKNOWN" in caplog.text


async def test_a_hung_source_is_cut_at_the_timeout():
    cfg = kh.HeaderConfig.from_dict({"aqawans": {"1": "127.0.0.1:1"}, "source_timeout": 0.2})
    s = kh.Sources(cfg, lambda: datetime.now(UTC))

    async def hang():
        await asyncio.sleep(60)

    s._aqawans = hang  # type: ignore[method-assign]
    got = await asyncio.wait_for(s.read(), 5)
    assert got["AQTEMP1"][0] == "UNKNOWN"


def test_pt100_line_parsing():
    now = datetime(2017, 10, 12, 6, 0, tzinfo=UTC)
    line = "2017-10-12 05:59:58.123456,25.0958827,Echelle Side"
    assert kh.parse_pt100_line(line, now, 600) == (25.0958827, "Echelle Side")
    assert kh.parse_pt100_line(line, now + timedelta(hours=1), 600)[0] == "UNKNOWN"
    assert kh.parse_pt100_line("garbage", now, 600)[0] == "UNKNOWN"


def test_header_config_is_checked():
    kh.HeaderConfig.from_dict(MINERVA["header"])
    for bad in (
        {"nope": 1},
        {"weather": {"url": "u", "fields": {"WINDSPD": {"from": "redis.wind", "unit": "degC"}}}},
        {"weather": {"fields": {}}},
        {"aqawans": {"x": "h:1"}},
        {"pdu": {"PUMPON": {"address": "h:1"}}},
        {"pt100": {"ssh": "h"}},
        {"pixel_size": [1]},
    ):
        with pytest.raises(ValueError):
            kh.HeaderConfig.from_dict(bad)


# -- the service, end to end with the simulator -------------------------------------------


@pytest.fixture
async def sim(tmp_path):
    s = await KiwiSpecSim(SimConfig(**FAST, data_dir=str(tmp_path / "pc"))).start()
    yield s
    await s.stop()


async def test_a_minerva_frame_has_every_legacy_keyword(sim, tmp_path, caplog):
    """The regression test for the legacy header: a science frame written
    with MINERVA's example header config (its sources unreachable here, so
    UNKNOWN) has every keyword of the 2017 legacy frame, the
    server-written ones included (the simulator writes them as the PC's
    server does); the object goes verbatim into the header and safe into
    the file name."""
    header = dict(MINERVA["header"])
    header["weather"] = {**header["weather"], "url": "http://127.0.0.1:1/weather/status"}
    header["aqawans"] = {"1": "127.0.0.1:1", "2": "127.0.0.1:1"}
    header["pdu"] = {k: {**v, "address": "127.0.0.1:1"} for k, v in header["pdu"].items()}
    header["pt100"] = {"dir": str(tmp_path / "pt100")}
    header["source_timeout"] = 3
    site = {**MINERVA["site"]}
    # The enclosure log the TEMPEnn keywords come from (as in
    # test_thermal_enclosure), read once before the frame.
    enc_dir = tmp_path / "enclosure"
    enc_dir.mkdir()
    log = "Thermal Enclosure Log 2026-12-06 UTC.csv"
    shutil.copy(Path(__file__).parent / "data" / "thermal_enclosure" / log, enc_dir / log)
    server = await KiwiSpecServer(
        service_config(
            sim,
            header=header,
            site=site,
            flux_source="fau",
            thermal_enclosure={"dir": str(enc_dir), "tolerance": 100},
        )
    ).start(status_loop=False)
    assert server.kiwispec.enclosure is not None
    server.kiwispec.enclosure.now = lambda: datetime(2026, 12, 7, 0, 0, 3, tzinfo=UTC)
    await server.kiwispec.read_enclosure()
    snaps = {t: snap() for t in ("T1", "T2", "T3", "T4")}
    try:
        async with httpx.AsyncClient(base_url=server.url, timeout=10) as http:
            with caplog.at_level(logging.WARNING):
                job = await run_job(
                    http,
                    "/expose",
                    {
                        "kind": "science",
                        "exptime": 0.2,
                        "object": "HD 217014",
                        "telescopes": ["T1", "T2", "T3", "T4"],
                        "night": "n20171012",
                        "targets": {t: {"ra": 344.3665905, "dec": 20.76883} for t in snaps},
                        "header": {"telescopes": snaps},
                    },
                    wait=20,
                )
    finally:
        await server.stop()
    assert job["state"] == "done", job
    r = job["results"][0]
    assert r["file"].startswith("n20171012.HD_217014.") and r["object"] == "HD 217014"
    assert "not file-safe" in caplog.text
    raw = tmp_path / "pc" / "n20171012" / r["file"]
    h = fits.Header.fromstring(raw.read_bytes()[: 2880 * 12].split(b"END" + b" " * 77)[0].decode())
    missing = [k for k in legacy_keys() if k not in h]
    assert not missing, missing
    assert h["OBJECT1"] == "HD 217014" and h["SITELAT"] == "31:40:49.5"
    assert h["FAUSTAT4"] == "GUIDING" and h["CCDMODE"] == 3
    assert isinstance(h["TEMPE01"], float) and "ENC" in h.comments["TEMPE01"]
    assert isinstance(h["MOONRA"], float) and isinstance(h["SUNALT"], float)
    assert h["MODEL"] == 850 and h["EXPTIME"] >= 0  # written by the "PC's server"


async def test_the_simulator_writes_the_server_keywords(sim, tmp_path):
    server = await KiwiSpecServer(service_config(sim)).start(status_loop=False)
    try:
        async with httpx.AsyncClient(base_url=server.url, timeout=10) as http:
            job = await run_job(http, "/expose", {"kind": "bias", "night": "n20261210"})
    finally:
        await server.stop()
    raw = tmp_path / "pc" / "n20261210" / job["results"][0]["file"]
    text = raw.read_bytes()[: 2880 * 4].decode("ascii", "replace")
    for kw in kh.SERVER_KEYWORDS:
        assert f"{kw:<8}=" in text, kw
    assert "PARAM0" not in text


# -- night labels ---------------------------------------------------------------------------


def mst(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=MST)


def test_utc_date_label_is_one_label_for_the_whole_night():
    utc = NightRule("America/Phoenix", label="utc_date")
    local = NightRule("America/Phoenix")
    # The legacy frame: DATE-OBS 2017-10-12T05:57 UTC, the evening of 10-11 MST.
    assert utc.name(datetime(2017, 10, 12, 5, 57, tzinfo=UTC)) == "n20171012"
    assert local.name(datetime(2017, 10, 12, 5, 57, tzinfo=UTC)) == "n20171011"
    # The whole night shares it: across 00:00 UTC (17:00 MST) and up to the
    # noon rollover; the afternoon before (calibrations) too.
    for t in (
        mst(2017, 10, 11, 12, 0),
        mst(2017, 10, 11, 16, 59),
        mst(2017, 10, 11, 17, 0),
        mst(2017, 10, 11, 17, 1),
        mst(2017, 10, 11, 23, 59),
        mst(2017, 10, 12, 11, 59),
    ):
        assert utc.name(t) == "n20171012", t
        assert local.name(t) == "n20171011", t
        # the night itself does not change
        assert utc.date(t) == local.date(t)
    assert utc.name(mst(2017, 10, 12, 12, 0)) == "n20171013"
    assert utc != local and utc == NightRule.from_site(
        {"timezone": "America/Phoenix", "night_label": "utc_date"}
    )
    assert utc.to_site()["night_label"] == "utc_date" and "night_label" not in local.to_site()


def test_utc_date_label_without_a_time_zone_name():
    rule = NightRule(longitude=-110.878977, label="utc_date")
    assert rule.name(mst(2017, 10, 11, 18)) == "n20171012"
    east = NightRule(longitude=150.0, label="utc_date")  # UTC+10: midnight is 14:00 UTC
    assert east.name(datetime(2026, 12, 10, 12, 0, tzinfo=UTC)) == "n20261210"


def test_night_label_is_checked_and_not_a_sky_site_key():
    with pytest.raises(ValueError):
        NightRule.from_site({"night_label": "utc"})
    assert "night_label" not in geo_site({"latitude": 1.0, "night_label": "utc_date"})


def test_frame_directories_take_the_label(tmp_path):
    store = FrameStore(tmp_path, "minerva", rule=NightRule("America/Phoenix", label="utc_date"))
    when = mst(2017, 10, 11, 22)
    assert store.directory("t1", store.night(when)).name == "n20171012"


def test_minerva_configs_label_nights_by_utc_date():
    for name in (
        "aqawan1.json",
        "dispatch.example.json",
        "kiwispec.example.json",
        "remote/aqawan1.json",
    ):
        site = json.loads((ROOT / "sites/minerva" / name).read_text())["site"]
        assert NightRule.from_site(site).label == "utc_date", name
