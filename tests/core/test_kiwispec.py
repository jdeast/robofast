"""KiwiSpec: the protocol clients, the service and its abort hook, against the
spectrograph-PC simulator.

Fast tier: everything runs in this process on loopback, with the
simulator's timings shrunk (readout, stage travel, exposure-meter period).
Nothing here talks to a real spectrograph.
"""

from __future__ import annotations

import asyncio
import json
import math
import struct
import time

import httpx
import pytest

from robofast.devices.kiwispec_client import (
    COMMANDS,
    FORBIDDEN,
    HEADER_CHUNK,
    HardwareNotAllowed,
    KiwiSpecError,
    KiwiSpecFailed,
    KiwiSpecProtocolError,
    KiwiSpecRefused,
    KiwiSpecTimeout,
    KiwiSpecUnreachable,
    SICameraClient,
    SpecServerClient,
    ccd_temperature,
    format_command,
    header_chunks,
    parse_camera_status,
    parse_si_packet,
    si_temp_raw,
)
from robofast.devices.kiwispec_service import (
    KiwiSpec,
    KiwiSpecConfig,
    KiwiSpecRemote,
    KiwiSpecServer,
    flux_weighted_midpoint,
    main,
    telescope_number,
)
from robofast.devices.kiwispec_sim import KiwiSpecSim, SimConfig

pytestmark = pytest.mark.virtual_time

FAST = dict(
    readout=0.2,
    stage_speed=400.0,
    stage_home_time=0.05,
    stage_power_cycle=0.1,
    expmeter_period=0.05,
    heater_tau=0.2,
    backlight_failsafe=0.5,
)


@pytest.fixture
async def sim():
    s = await KiwiSpecSim(SimConfig(**FAST)).start()
    yield s
    await s.stop()


def service_config(sim: KiwiSpecSim, **over) -> KiwiSpecConfig:
    d = {
        "listen": "127.0.0.1:0",
        "telescopes": ["T1", "T2", "T3", "T4"],
        "spectrograph": {
            "host": "127.0.0.1",
            "port": sim.spec_port,
            "connect_timeout": 0.5,
            "send_timeout": 0.5,
            "max_reply_timeout": 0.5,
        },
        "camera": {
            "host": "127.0.0.1",
            "port": sim.camera_port,
            "connect_timeout": 0.5,
            "command_timeout": 0.5,
        },
        "stage_poll": 0.02,
        "stage_timeout": 1.0,
        "heater_wait": 0.3,
        "readout_time": 0.2,
        "exposure_margin": 1.0,
        "expmeter_poll": 0.05,
        "expmeter_period": 0.05,
        "abort_timeout": 1.5,
        "save_timeout": 2.0,
        "save_retry": 0.1,
        "status_interval": 0.2,
        "status_timeout": 3.0,
        # The generic lamp kinds, for the tests of the mechanics; MINERVA's
        # config has neither (test_minerva_is_iodine_only).
        "lamp_frames": ["thar", "fiberflat"],
        "slit_flat_led": True,
        # The legacy exposure meter's mechanics; MINERVA uses the FAU flux
        # (test_kiwispec_flux.py).
        "flux_source": "expmeter",
        **over,
    }
    return KiwiSpecConfig.from_dict(d)


@pytest.fixture
async def service(sim):
    server = await KiwiSpecServer(service_config(sim)).start(status_loop=False)
    yield server
    await server.stop()


@pytest.fixture
async def http(service):
    async with httpx.AsyncClient(base_url=service.url, timeout=10) as c:
        yield c


def spec_client(sim: KiwiSpecSim, **kw) -> SpecServerClient:
    kw = {"connect_timeout": 0.5, "send_timeout": 0.5, "max_reply_timeout": 0.5, **kw}
    return SpecServerClient("127.0.0.1", sim.spec_port, **kw)


async def run_job(http: httpx.AsyncClient, path: str, body: dict, wait: float = 10.0) -> dict:
    r = await http.post(path, json=body)
    assert r.status_code == 202, r.text
    job = r.json()
    r = await http.get(f"/jobs/{job['id']}", params={"wait": wait})
    return r.json()


# -- the spectrograph server protocol ------------------------------------------------

ARGS = {
    "cell_heater_set_temp": 55.0,
    "i2stage_move": "out",
    "i2stage_movef": 42.5,
    "set_file_name": "n20261031.test.0001.fits",
    "write_header": '{"A": ',
    "write_header_done": '["b", "c"]}',
}


@pytest.mark.parametrize("name", sorted(COMMANDS))
async def test_every_allowlisted_command_against_the_simulator(sim, name):
    client = spec_client(sim)
    if name == "save_image":
        sim.buffer_image = {"exptime_actual": 1.0}
        await client.call("set_file_name", "n20261031.x.0001.fits")
    if name == "write_header_done":
        sim.files["n20261031.test.0001.fits"] = {"header": {}}
        sim.file_name = "n20261031.test.0001.fits"
        sim.header_buffer = '{"A": '
    fields = await client.call(name, ARGS.get(name))
    assert sim.commands[-1] == name
    assert isinstance(fields, list)
    assert not sim.crashed


async def test_typed_replies(sim):
    c = spec_client(sim)
    assert await c.cell_heater_set_temp(54.5) == 54.5
    assert await c.cell_heater_get_set_temp() == 54.5
    assert isinstance(await c.cell_heater_temp(), float)
    assert await c.spec_pressure() == pytest.approx(0.002)
    pos = await c.stage_position()
    assert (pos.mm, pos.name) == (11.0, "in")
    await c.stage_move("out")
    await asyncio.sleep(0.4)
    pos = await c.stage_position()
    assert (pos.mm, pos.name) == (102.0, "out")
    await c.stage_move_mm(50.0)
    await asyncio.sleep(0.3)
    assert (await c.stage_position()).name == "unknown"
    assert await c.get_index() == 1
    await c.reset_expmeter()
    sim.set_sky(1000.0)
    await asyncio.sleep(0.3)
    assert await c.expmeter_total() > 0


@pytest.mark.parametrize("name", sorted(FORBIDDEN))
async def test_forbidden_commands_are_never_sent(sim, name):
    with pytest.raises(KiwiSpecRefused):
        await spec_client(sim).call(name)
    assert sim.commands == []


@pytest.mark.parametrize(
    ("name", "arg"),
    [
        ("i2stage_movef", 151.0),
        ("i2stage_movef", -1.0),
        ("i2stage_movef", float("nan")),
        ("i2stage_move", "in; rm"),
        ("set_file_name", "a b.fits"),
        ("write_header", "it's"),
        ("write_header", "back\\slash"),
        ("write_header", "x" * 1100),
        ("cell_heater_on", "now"),
        ("not_a_command", None),
    ],
)
def test_arguments_are_validated(name, arg):
    with pytest.raises(KiwiSpecRefused):
        format_command(name, arg)


async def raw(sim: KiwiSpecSim, data: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", sim.spec_port)
    writer.write(data)
    await writer.drain()
    reply = await asyncio.wait_for(reader.read(), 2)
    writer.close()
    return reply


async def test_simulator_reproduces_the_legacy_quirks(sim):
    # exactly two tokens
    assert await raw(sim, b"get_index") == b"fail"
    # a quote switches repr() to double quotes: the command token is mangled
    assert await raw(sim, b"write_header it's") == b"fail"
    # a command routed to a method the server lacks kills the listener
    assert await raw(sim, b"thar_turn_on None") == b""
    await asyncio.sleep(0.1)
    assert sim.crashed
    with pytest.raises(KiwiSpecUnreachable):
        await spec_client(sim).cell_heater_temp()
    await sim.restart("spec", downtime=0.05)
    assert await spec_client(sim).cell_heater_temp() > 0


def test_header_chunks_never_start_with_whitespace():
    text = json.dumps({f"KEY{i}": ["a value with spaces", "and a comment"] for i in range(80)})
    chunks = header_chunks(text)
    assert "".join(chunks) == text
    assert all(len(c) <= HEADER_CHUNK for c in chunks)
    assert all(not c[0].isspace() for c in chunks)


async def test_long_header_round_trips(sim):
    c = spec_client(sim)
    sim.files["f.fits"] = {"header": {}}
    await c.call("set_file_name", "f.fits")
    header = {f"KEY{i:03d}": [f"value {i} with spaces", "comment"] for i in range(60)}
    text = json.dumps(header)
    assert len(text) > 3 * HEADER_CHUNK
    await c.write_header(text)
    assert sim.files["f.fits"]["header"] == {k: list(v) for k, v in header.items()}


async def test_hung_server_is_bounded(sim):
    sim.set_fault("hang")
    c = spec_client(sim, max_attempts=2, retry_delay=0.05)
    t0 = time.monotonic()
    with pytest.raises(KiwiSpecTimeout):
        await c.cell_heater_temp()
    assert time.monotonic() - t0 < 4.0
    # a move is never retried
    n = len(sim.commands)
    with pytest.raises(KiwiSpecError_):
        await c.stage_move("out")
    sim.set_fault("hang", False)
    assert len(sim.commands) <= n + 1
    assert await c.cell_heater_temp() > 0  # the wire lock was released


KiwiSpecError_ = (KiwiSpecTimeout, KiwiSpecUnreachable)


async def test_garbled_reply_is_retried_then_reported(sim):
    sim.set_fault("garble")
    c = spec_client(sim, max_attempts=3, retry_delay=0.01)
    with pytest.raises(KiwiSpecProtocolError):
        await c.cell_heater_temp()
    assert sim.commands.count("cell_heater_temp") == 3
    with pytest.raises(KiwiSpecProtocolError):
        await c.stage_move("out")
    assert sim.commands.count("i2stage_move") == 1


async def test_fail_reply_is_final(sim):
    c = spec_client(sim)
    with pytest.raises(KiwiSpecFailed):
        await c.call("save_image")  # nothing in the camera buffer
    assert sim.commands.count("save_image") == 1


# -- the SI camera protocol ------------------------------------------------------------


def test_camera_status_real_bytes():
    """A GetStatusFromCamera reply as the real SI Image sent it (2026-11-05):
    binary floats, ending in zeros that must not be stripped."""
    values = [-80.5, 25.7] + [0.0] * 8 + [1.0] + [0.0] * 5
    payload = struct.pack(">16f", *values)
    raw = struct.pack(">IBBiHH", 14 + len(payload), 131, 1, 0, 2002, len(payload)) + payload
    pkt = parse_si_packet(raw)
    assert pkt.payload == payload
    status = parse_camera_status(pkt.payload)
    assert ccd_temperature(status) == -80.5
    assert status["Backplate Temperature"] == pytest.approx(25.7)
    assert status["status[10]"] == 1.0
    with pytest.raises(KiwiSpecProtocolError):
        parse_camera_status(b"CCD Temperature,-90.0\n")


async def test_camera_client(sim):
    cam = SICameraClient("127.0.0.1", sim.camera_port, command_timeout=1.0)
    try:
        await cam.set_readout_mode(3)
        await cam.set_ccd_format(50, 2090, 1, 0, 2052, 1)
        await cam.set_cooler(True)
        assert await cam.ccd_temperature() == -90.0
        acq = await cam.start_acquisition(0.1, dark=True)
        await acq.wait(2.0)
        assert sim.buffer_image["dark"] is True
        assert sim.buffer_image["exptime_actual"] == pytest.approx(0.1, abs=0.05)
        # terminate ends the exposure early; the frame is still read out
        acq = await cam.start_acquisition(10.0, dark=False)
        await asyncio.sleep(0.2)
        await cam.terminate(timeout=1.0)
        await acq.wait(2.0)
        assert sim.buffer_image["terminated"] is True
        assert sim.buffer_image["exptime_actual"] < 1.0
    finally:
        await cam.close()


async def test_camera_restart_fails_the_acquisition_at_once(sim):
    cam = SICameraClient("127.0.0.1", sim.camera_port, command_timeout=1.0)
    try:
        acq = await cam.start_acquisition(10.0, dark=False)
        await sim.restart("camera", downtime=0.05)
        t0 = time.monotonic()
        with pytest.raises(Exception, match="connection"):
            await acq.wait(5.0)
        assert time.monotonic() - t0 < 1.0
        assert await cam.ccd_temperature() == -90.0  # reconnects
    finally:
        await cam.close()


# -- exposure-meter math --------------------------------------------------------------


def sampled(rate, T: float, dt: float) -> list[tuple[float, float]]:
    out, total, t = [(0.0, 0.0)], 0.0, 0.0
    n = round(T / dt)
    for i in range(n):
        a, b = i * dt, (i + 1) * dt
        total += rate((a + b) / 2) * dt
        t = b
        out.append((t, total))
    return out


@pytest.mark.parametrize(
    ("rate", "analytic"),
    [
        (lambda t: 100.0, 5.0),  # constant: the middle
        (lambda t: 10.0 * t, 2 * 10 / 3),  # linear ramp: 2T/3
        (lambda t: math.exp(-t / 2), None),  # clouds coming in
    ],
)
def test_flux_weighted_midpoint_matches_analytic(rate, analytic):
    T, tau = 10.0, 2.0
    if analytic is None:
        # integral of t e^{-t/tau} over [0, T] / integral of e^{-t/tau}
        num = tau**2 * (1 - math.exp(-T / tau) * (1 + T / tau))
        den = tau * (1 - math.exp(-T / tau))
        analytic = num / den
    mid, counts = flux_weighted_midpoint(sampled(rate, T, 0.01), 0.0, T)
    assert mid == pytest.approx(analytic, abs=1e-3)
    assert counts > 0


def test_flux_weighted_midpoint_clips_to_the_window():
    samples = [(0.0, 0.0), (1.0, 10.0), (2.0, 20.0), (3.0, 30.0)]
    mid, counts = flux_weighted_midpoint(samples, 0.5, 2.0)
    assert counts == pytest.approx(15.0)
    assert mid == pytest.approx(1.25)
    assert flux_weighted_midpoint([(0.0, 0.0), (1.0, 0.0)], 0, 1) == (None, 0.0)


# -- the service ---------------------------------------------------------------------


async def test_status(http, sim):
    r = await http.get("/status", params={"refresh": 1})
    s = r.json()
    assert r.status_code == 200
    assert s["readings"]["stage"]["value"] == {"mm": 11.0, "name": "in"}
    assert s["readings"]["ccd_temp"]["value"] == -90.0
    assert s["busy"] is None
    assert s["alarms"] == []


async def test_configure(http, sim):
    r = await http.post("/configure", json={"iodine": "out", "led": True, "heater_setpoint": 54})
    assert r.status_code == 200, r.text
    assert r.json()["stage"] == {"mm": 102.0, "name": "out"}
    assert sim.led_on and sim.heater_setpoint == 54.0
    r = await http.post("/configure", json={"iodine": 40.0, "led": False})
    assert r.json()["stage"]["mm"] == 40.0 and not sim.led_on
    assert (await http.post("/configure", json={"iodine": "sideways"})).status_code == 400


async def test_configure_waits_for_the_stage_to_stop(http, sim):
    """Within ``stage_tolerance`` is not arrived: a stage still creeping into
    place reads "unknown" (the server names a position only at round(mm,
    1)). Once failed on CI as {'mm': 101.91, 'name': 'unknown'}."""
    r = await http.post("/configure", json={"iodine": 101.95})
    assert r.json()["stage"]["mm"] == 101.95
    sim.config.stage_speed = 0.5  # 0.05 mm (inside the 0.1 mm tolerance) takes 0.1 s
    r = await http.post("/configure", json={"iodine": "out"})
    assert r.status_code == 200, r.text
    assert r.json()["stage"] == {"mm": 102.0, "name": "out"}


async def test_science_exposure(http, sim):
    sim.set_sky(2000.0)
    job = await run_job(
        http,
        "/expose",
        {"kind": "science", "exptime": 1.0, "object": "HD1234", "telescopes": ["T1", "T3"]},
    )
    assert job["state"] == "done", job
    r = job["results"][0]
    assert r["ended_by"] == "time"
    assert r["exptime"] == pytest.approx(1.0, abs=0.1)
    assert r["iodine"]["name"] == "in"
    # constant rate: the flux-weighted midpoint is the middle of the exposure
    assert r["flux_midpoint_s"] == pytest.approx(0.5, abs=0.08)
    assert r["expmeter_counts"] == pytest.approx(2000.0, rel=0.15)
    assert r["flux_midpoint_jd"] > 2460000
    saved = sim.files[r["file"]]
    assert r["file"].endswith(".HD1234.0001.fits")
    assert saved["dark"] is False
    assert saved["header"]["FIBFEED"][0] == "T1,T3"
    assert saved["header"]["FLUXMID"][0] == pytest.approx(r["flux_midpoint_jd"])
    assert saved["header"]["EXPTERM"][0] == "time"
    assert sim.heater_on


async def test_test_frames_are_marked_in_name_and_header(sim):
    """A rehearsal / dry run's spectra are test frames (docs/data.md "Test
    frames"): 2026-11-19 the legacy pipeline extracted dry-run frames that
    had real object names and IMAGETYP science."""
    server = await KiwiSpecServer(service_config(sim, test_frames=True)).start(status_loop=False)
    try:
        async with httpx.AsyncClient(base_url=server.url, timeout=10) as http:
            assert (await http.get("/status")).json()["test_frames"] is True
            job = await run_job(
                http,
                "/expose",
                {"kind": "science", "exptime": 0.5, "object": "HD1234", "telescopes": ["T1"]},
            )
            assert job["state"] == "done", job
            r = job["results"][0]
            # The name the spectrograph PC saves under: the legacy extraction
            # skips every name containing "test".
            assert r["file"].endswith(".HD1234.test.0001.fits") and r["test"] is True
            assert r["kind"] == "science"
            h = sim.files[r["file"]]["header"]
            assert h["IMAGETYP"][0] == "test" and h["TESTTYP"][0] == "science"
            job = await run_job(http, "/calibrate", {"frames": [{"kind": "bias", "n": 1}]})
            (b,) = job["results"]
            assert ".test." in b["file"] and sim.files[b["file"]]["header"]["IMAGETYP"][0] == "test"
    finally:
        await server.stop()


async def test_ordinary_frames_are_not_test_frames(http, sim):
    assert (await http.get("/status")).json()["test_frames"] is False
    job = await run_job(http, "/calibrate", {"frames": [{"kind": "bias", "n": 1}]})
    (b,) = job["results"]
    assert "test" not in b["file"] and b["test"] is False
    h = sim.files[b["file"]]["header"]
    assert h["IMAGETYP"][0] == "bias" and "TESTTYP" not in h


# -- header keywords the RV pipeline asked for (specfast 2026-11-23) ----------------


async def test_header_has_pressure_simulate_and_targets_per_telescope(http, sim):
    """SPECPRES, SIMULATE and, for every telescope feeding the fiber,
    legacy's TARGRAn/TARGDECn/PMRAn/PMDECn (+ epoch, parallax, RV): given
    in the request, else UNKNOWN; never for a telescope not feeding."""
    hd = {"ra": 26.0175, "dec": -15.9375, "pm_ra": -1729.7, "pm_dec": 855.3, "epoch": 2000.0}
    job = await run_job(
        http,
        "/expose",
        {
            "kind": "science",
            "exptime": 0.3,
            "object": "HD10700",
            "telescopes": ["T1", "T3"],
            "targets": {"T1": {**hd, "parallax": 273.8, "rv": -16.7}},
        },
    )
    assert job["state"] == "done", job
    r = job["results"][0]
    h = sim.files[r["file"]]["header"]
    assert h["SPECPRES"] == [0.002, "Spectrograph pressure (mbar)"]
    # Detector constants, units in the comments (JDE 2026-11-23: the measured gain).
    assert h["GAIN"] == [1.265, "Detector gain (e-/ADU), photon transfer 2016-19"]
    assert h["RDNOISE"] == [3.63, "Detector read noise (e-)"]
    assert h["SIMULATE"] == [True, "Simulated spectrograph: no light"]
    assert h["TARGRA1"] == [26.0175, "Target RA (ICRS deg at TARGEPO1)"]
    assert h["TARGDEC1"] == [-15.9375, "Target Dec (ICRS deg at TARGEPO1)"]
    assert h["PMRA1"] == [-1729.7, "Target PM in RA*cos(Dec) (mas/yr)"]
    assert h["PMDEC1"] == [855.3, "Target Proper Motion in DEC (mas/yr)"]
    assert h["TARGEPO1"] == [2000.0, "Epoch of TARGRA1/TARGDEC1 (Julian yr)"]
    assert h["PARLAX1"] == [273.8, "Target Parallax (mas)"]
    assert h["RV1"] == [-16.7, "Target RV (km/s)"]
    # T3 feeds without coordinates: every keyword written, UNKNOWN.
    for stem in ("TARGRA", "TARGDEC", "PMRA", "PMDEC", "TARGEPO", "PARLAX", "RV"):
        assert h[f"{stem}3"][0] == "UNKNOWN", stem
        assert f"{stem}2" not in h and f"{stem}4" not in h
    assert r["spec_pressure"] == 0.002 and r["simulated"] is True
    assert r["targets"]["T1"]["n"] == 1 and r["targets"]["T3"] == {"n": 3}


async def test_targets_are_optional_and_checked(http, sim):
    """Backwards compatible: a request without ``targets`` still gets every
    feeding telescope's keywords (UNKNOWN). A telescope not feeding the
    frame, or an unknown key, is refused; a bad value is only left out."""
    job = await run_job(
        http, "/expose", {"kind": "science", "exptime": 0.2, "object": "X", "telescopes": ["T2"]}
    )
    h = sim.files[job["results"][0]["file"]]["header"]
    assert h["TARGRA2"][0] == "UNKNOWN" and h["PMRA2"][0] == "UNKNOWN"
    base = {"kind": "science", "exptime": 0.2, "object": "X", "telescopes": ["T2"]}
    for targets in ({"T1": {"ra": 1.0}}, {"T2": {"ra": 1.0, "glon": 3.0}}, {"T2": 5}, [1]):
        r = await http.post("/expose", json={**base, "targets": targets})
        assert r.status_code == 400, (targets, r.text)
    job = await run_job(
        http, "/expose", {**base, "targets": {"T2": {"ra": 400.0, "dec": "x", "pm_ra": 3.0}}}
    )
    h = sim.files[job["results"][0]["file"]]["header"]
    assert h["TARGRA2"][0] == "UNKNOWN" and h["TARGDEC2"][0] == "UNKNOWN"
    assert h["PMRA2"][0] == 3.0
    # A calibration frame has no telescopes, so no target keywords.
    job = await run_job(http, "/calibrate", {"frames": [{"kind": "bias", "n": 1}]})
    h = sim.files[job["results"][0]["file"]]["header"]
    assert not any(k.startswith("TARGRA") for k in h) and h["SIMULATE"][0] is True


def test_telescope_numbers():
    assert telescope_number("T1", ["T1", "T2"]) == 1
    assert telescope_number("t4", ["t4"]) == 4
    assert telescope_number("east", ["west", "east"]) == 2


async def test_spec_pressure_unknown_when_unread_or_stale(http, sim, service):
    """SPECPRES is the reading at the exposure's start: the status loop's if
    recent, else a read now; a failed read is UNKNOWN (with a warning), and a
    stale reading is never written in its place (legacy wrote -999)."""
    k = service.kiwispec

    async def broken():
        raise KiwiSpecTimeout("get_spec_pressure: no reply")

    k.spec.spec_pressure = broken
    k.readings["spec_pressure"] = {"value": 0.001, "at": 0.0, "ok_at": time.time() - 3600}
    job = await run_job(http, "/calibrate", {"frames": [{"kind": "bias", "n": 1}]})
    r = job["results"][0]
    assert sim.files[r["file"]]["header"]["SPECPRES"] == [
        "UNKNOWN",
        "Spectrograph pressure (mbar)",
    ]
    assert r["spec_pressure"] is None
    assert any("spectrograph pressure unknown" in w for w in r["warnings"])
    # A recent reading (the status loop's) is used without a read.
    k.readings["spec_pressure"] = {"value": 0.0042, "at": time.time(), "ok_at": time.time()}
    job = await run_job(http, "/calibrate", {"frames": [{"kind": "bias", "n": 1}]})
    assert sim.files[job["results"][0]["file"]]["header"]["SPECPRES"][0] == 0.0042


async def test_simulate_is_false_for_the_real_spectrograph(sim):
    """SIMULATE is T only for a simulator: with the hardware gate closed only
    a verified simulator is reachable; with it open (the real PC), F unless
    the endpoint verifies as a simulator."""
    real = KiwiSpecServer(gate_config(allow_hardware=True), hardware=True)
    assert real.kiwispec.hardware is True and real.kiwispec.simulated() is False
    assert json.loads(KiwiSpec._header(header_result(simulated=False)))["SIMULATE"] == [
        False,
        "Simulated spectrograph: no light",
    ]
    # The gate open, but the endpoints are this simulator: still T.
    opened = KiwiSpecServer(service_config(sim, allow_hardware=True), hardware=True)
    assert opened.kiwispec.simulated() is True
    assert KiwiSpecServer(service_config(sim)).kiwispec.simulated() is True


def header_result(**over) -> dict:
    """A frame result as :meth:`KiwiSpec._take` makes it, for ``_header``."""
    return {
        "kind": "science",
        "object": "X",
        "ended_by": "time",
        "flux_source": "none",
        "expmeter_counts": None,
        "fau_counts": None,
        "target_counts": None,
        "flux_midpoint_jd": None,
        "iodine": {"mm": 11.0, "name": "in", "requested": "in"},
        "telescopes": ["T1"],
        "targets": {"T1": {"n": 1}},
        **over,
    }


def test_test_frames_config_is_a_bool(sim):
    with pytest.raises(ValueError, match="test_frames"):
        service_config(sim, test_frames="yes")


async def test_flux_midpoint_follows_a_ramp(http, sim):
    # Ramp from the moment the camera starts, not from set_sky(): the delay
    # before the shutter opens varies on a loaded runner and would pull the
    # midpoint below 2T/3.
    t0 = sim.clock()
    opened: list[float] = []

    def ramp(t: float) -> float:
        if not opened:
            acq = sim.acquisition
            if not acq or "start" not in acq:
                return 0.0
            opened.append(acq["start"])
        return 4000.0 * max(0.0, t0 + t - opened[0])

    sim.set_sky(ramp)
    job = await run_job(
        http,
        "/expose",
        {"kind": "science", "exptime": 1.5, "telescopes": ["T2"], "iodine": False, "object": "x"},
    )
    r = job["results"][0]
    assert job["state"] == "done", job
    assert r["iodine"]["name"] == "out"
    assert 0.9 < r["flux_midpoint_s"] < 1.15  # 2T/3 = 1.0


async def test_exposure_meter_terminates(http, sim):
    sim.set_sky(1000.0)
    job = await run_job(
        http,
        "/expose",
        {
            "kind": "science",
            "exptime": 5.0,
            "telescopes": ["T1"],
            "target_counts": 500,
            "object": "x",
        },
    )
    r = job["results"][0]
    assert r["ended_by"] == "counts", job
    assert 0.3 < r["exptime"] < 1.0
    assert r["expmeter_counts"] == pytest.approx(r["exptime"] * 1000, rel=0.2)
    assert sim.files[r["file"]]["terminated"] is True
    assert sim.files[r["file"]]["header"]["MEXPFLUX"][0] == 500


async def test_stop_keeps_the_frame(http, sim):
    r = await http.post("/expose", json={"kind": "thar", "exptime": 5.0})
    job = r.json()
    await asyncio.sleep(0.6)
    assert (await http.post("/stop")).json()["stopped"] is True
    job = (await http.get(f"/jobs/{job['id']}", params={"wait": 5})).json()
    assert job["state"] == "done"
    assert job["results"][0]["ended_by"] == "stop"
    assert job["results"][0]["file"] in sim.files


async def test_abort_mid_exposure(http, sim):
    r = await http.post(
        "/expose", json={"kind": "science", "exptime": 20, "telescopes": ["T1"], "object": "x"}
    )
    job = r.json()
    await asyncio.sleep(0.6)
    assert sim.acquisition is not None
    t0 = time.monotonic()
    r = await http.post("/abort", json={"reason": "test"})
    assert time.monotonic() - t0 < 1.5
    a = r.json()
    assert a["aborted"] and a["ended"]
    assert a["job"]["state"] == "aborted"
    assert sim.files == {}  # discarded
    assert sim.acquisition is None
    # the spectrograph is free again
    job = await run_job(http, "/expose", {"kind": "bias"})
    assert job["state"] == "done", job


async def test_one_job_at_a_time(http, sim):
    r = await http.post("/expose", json={"kind": "dark", "exptime": 2})
    assert r.status_code == 202
    assert (await http.post("/expose", json={"kind": "bias"})).status_code == 409
    assert (await http.post("/configure", json={"led": True})).status_code == 409
    assert (await http.post("/backlight", json={"on": True})).status_code == 409
    assert (await http.get("/status")).json()["busy"].startswith("job")
    await http.post("/abort", json={"reason": "test"})


async def test_concurrent_submits_get_one_job(http, sim):
    rs = await asyncio.gather(
        *(http.post("/expose", json={"kind": "bias"}) for _ in range(5)),
    )
    assert sorted(r.status_code for r in rs) == [202, 409, 409, 409, 409]


async def test_calibration_sequence(http, sim):
    job = await run_job(
        http,
        "/calibrate",
        {
            "frames": [
                {"kind": "bias", "n": 2},
                {"kind": "dark", "exptime": 0.1},
                {"kind": "slitflat", "exptime": 0.1},
            ]
        },
    )
    assert job["state"] == "done", job
    files = [r["file"] for r in job["results"]]
    assert [f.split(".")[1] for f in files] == ["Bias", "Bias", "Dark", "slitFlat"]
    assert [sim.files[f]["dark"] for f in files] == [True, True, True, False]
    flat = job["results"][3]
    assert flat["led_on"] and flat["iodine"]["name"] == "flat"
    bad = await http.post("/calibrate", json={"frames": [{"kind": "science", "exptime": 1}]})
    assert bad.status_code == 400


@pytest.mark.parametrize(
    "body",
    [
        {"kind": "science", "exptime": 1, "object": "x"},  # no telescopes
        {"kind": "science", "exptime": 1, "telescopes": ["T1"]},  # no object
        {"kind": "science", "exptime": 1, "telescopes": ["T9"], "object": "x"},
        {"kind": "science", "exptime": 1, "telescopes": ["T1", "T1"], "object": "x"},
        {"kind": "thar", "exptime": 1, "telescopes": ["T1"]},
        {"kind": "dark", "exptime": 1, "target_counts": 5},
        {"kind": "dark", "exptime": -1},
        {"kind": "dark", "exptime": 1e6},
        {"kind": "dark", "exptime": 1, "iodine": "out"},
        {"kind": "science", "exptime": 1, "telescopes": ["T1"], "object": "it's"},
        {"kind": "selfie", "exptime": 1},
    ],
)
async def test_bad_requests(http, body):
    assert (await http.post("/expose", json=body)).status_code == 400


async def test_backlight_pauses_the_exposure_meter(http, sim):
    r = await http.post("/backlight", json={"on": True})
    assert r.json() == {"backlight_on": True}
    assert sim.backlight_on and not sim.expmeter_logging
    await asyncio.sleep(0.2)
    assert not sim.expmeter_tripped
    await http.post("/backlight", json={"on": False})
    assert not sim.backlight_on and sim.expmeter_logging


async def test_no_backlight_never_commands_it(sim):
    """backlight false: frames do not send "backlight off" (a dead servo makes
    the legacy server answer fail), and /backlight is refused."""
    sim.backlight_arm = "in"  # would be moved out if the service touched it
    server = await KiwiSpecServer(service_config(sim, backlight=False)).start(status_loop=False)
    try:
        async with httpx.AsyncClient(base_url=server.url, timeout=10) as http:
            job = await run_job(http, "/expose", {"kind": "bias"})
            assert job["state"] == "done", job
            assert sim.backlight_arm == "in"
            r = await http.post("/backlight", json={"on": True})
            assert r.status_code == 409 and "no backlight" in r.json()["error"]
            assert not sim.backlight_on
    finally:
        await server.stop()


async def test_expmeter_disabled_falls_back_to_time(sim):
    sim.config.expmeter_enabled = False
    sim.expmeter_total = None
    sim.expmeter_logging = False
    server = await KiwiSpecServer(service_config(sim)).start(status_loop=False)
    try:
        async with httpx.AsyncClient(base_url=server.url, timeout=10) as http:
            # the legacy server answers reset with success (the attribute is
            # created) but nothing ever adds to it
            job = await run_job(
                http,
                "/expose",
                {
                    "kind": "science",
                    "exptime": 0.5,
                    "telescopes": ["T1"],
                    "target_counts": 9,
                    "object": "x",
                },
            )
    finally:
        await server.stop()
    r = job["results"][0]
    assert job["state"] == "done"
    assert r["ended_by"] == "time"
    assert r["flux_midpoint_s"] is None


# -- faults ----------------------------------------------------------------------------


async def test_hung_server_fails_bounded_and_releases(http, sim, service):
    sim.set_fault("hang")
    t0 = time.monotonic()
    job = await run_job(http, "/expose", {"kind": "bias"}, wait=20)
    assert job["state"] == "failed", job
    assert time.monotonic() - t0 < 10
    r = await http.post("/configure", json={"led": True})
    assert r.status_code == 503  # not 409: nothing is held
    sim.set_fault("hang", False)
    job = await run_job(http, "/expose", {"kind": "bias"})
    assert job["state"] == "done", job


async def test_hung_camera_abort_is_bounded(http, sim, service):
    r = await http.post("/expose", json={"kind": "dark", "exptime": 10})
    await asyncio.sleep(0.4)
    sim.set_fault("camera_hang")
    t0 = time.monotonic()
    a = (await http.post("/abort", json={"reason": "weather"})).json()
    elapsed = time.monotonic() - t0
    assert elapsed < service.config.abort_timeout + 2
    assert a["job"]["state"] in ("aborted", "failed")
    status = (await http.get("/status")).json()
    assert status["busy"] is None
    sim.set_fault("camera_hang", False)
    await sim.restart("camera", downtime=0.05)
    job = await run_job(http, "/expose", {"kind": "bias"})
    assert job["state"] == "done", job
    del r


async def test_spec_server_restart_mid_exposure(http, sim):
    sim.set_sky(1000.0)
    r = await http.post(
        "/expose", json={"kind": "science", "exptime": 1.5, "telescopes": ["T1"], "object": "x"}
    )
    job = r.json()
    await asyncio.sleep(0.5)
    # The service has read a non-zero total before the restart (under load
    # the first readings can still be 0, and a fresh 0 is not "backwards").
    deadline = time.monotonic() + 3
    while (sim.expmeter_total or 0) < 200 and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)
    await sim.restart("spec", downtime=0.4)
    job = (await http.get(f"/jobs/{job['id']}", params={"wait": 10})).json()
    # the camera is a separate program: the frame completes and is saved once
    # the server is back; the exposure meter's total did not survive
    assert job["state"] == "done", job
    res = job["results"][0]
    assert res["file"] in sim.files
    assert any("exposure meter" in w for w in res["warnings"])


async def test_camera_restart_mid_exposure(http, sim):
    r = await http.post("/expose", json={"kind": "dark", "exptime": 5})
    job = r.json()
    await asyncio.sleep(0.4)
    t0 = time.monotonic()
    await sim.restart("camera", downtime=0.05)
    job = (await http.get(f"/jobs/{job['id']}", params={"wait": 10})).json()
    assert job["state"] == "failed" and "connection" in job["error"], job
    assert time.monotonic() - t0 < 2
    job = await run_job(http, "/expose", {"kind": "bias"})
    assert job["state"] == "done", job


async def test_warm_ccd_refuses_exposures(http, sim):
    sim.set_fault("ccd_warm")
    job = await run_job(http, "/expose", {"kind": "bias"})
    assert job["state"] == "failed" and "CCD temperature" in job["error"]
    assert sim.camera_commands.count(1037) == 0  # never acquired
    status = (await http.get("/status", params={"refresh": 1})).json()
    assert any("CCD temperature" in a for a in status["alarms"])


async def test_stuck_stage_fails_bounded(http, sim, service):
    sim.set_fault("stage_stuck")
    t0 = time.monotonic()
    job = await run_job(http, "/expose", {"kind": "thar", "exptime": 0.1})
    assert job["state"] == "failed" and "stuck" in job["error"], job
    assert time.monotonic() - t0 < service.config.stage_timeout + 2
    assert sim.files == {}


async def test_garbled_replies_show_in_status(http, sim):
    sim.set_fault("garble")
    status = (await http.get("/status", params={"refresh": 1})).json()
    assert status["readings"]["heater_temp"]["error"].startswith("KiwiSpecProtocolError")
    assert status["alarms"]


# -- the abort hook (sequencer cleanup) ------------------------------------------------


async def test_abort_hook_for_the_sequencer_cleanup(service, sim):
    """Weather goes unsafe mid-spectrum: the sequencer's cleanup calls the
    hook, which ends the exposure (frame discarded) and frees the spectrograph."""
    remote = KiwiSpecRemote(service.url)
    job = await remote.expose(kind="science", exptime=30, telescopes=["T1", "T2"], object="HD1")
    await asyncio.sleep(0.5)
    t0 = time.monotonic()
    assert await remote.abort("weather unsafe") is True
    assert time.monotonic() - t0 < 2
    job = await remote.job(job["id"])
    assert job["state"] == "aborted" and job["abort_reason"] == "weather unsafe"
    assert (await remote.status())["busy"] is None
    # nothing running: still True
    assert await remote.abort("again") is True


async def test_abort_hook_never_raises():
    remote = KiwiSpecRemote("http://127.0.0.1:9")  # nothing listens there
    t0 = time.monotonic()
    assert await remote.abort("weather unsafe", timeout=2) is False
    assert time.monotonic() - t0 < 3


# -- the hardware-safety gate ------------------------------------------------------------


TEST_NET = "192.0.2.10"  # RFC 5737 documentation address; never contacted


def gate_config(sim_like_port: int = 1, **over) -> KiwiSpecConfig:
    return KiwiSpecConfig.from_dict(
        {
            "spectrograph": {"host": TEST_NET, "port": sim_like_port},
            "camera": {"host": TEST_NET, "port": sim_like_port},
            "telescopes": ["T1"],
            **over,
        }
    )


def test_non_loopback_is_refused_without_both_permissions():
    with pytest.raises(HardwareNotAllowed):
        KiwiSpecServer(gate_config())
    with pytest.raises(HardwareNotAllowed):
        KiwiSpecServer(gate_config(), hardware=True)
    with pytest.raises(HardwareNotAllowed):
        KiwiSpecServer(gate_config(allow_hardware=True))
    with pytest.raises(HardwareNotAllowed):
        SpecServerClient(TEST_NET)
    with pytest.raises(HardwareNotAllowed):
        SICameraClient(TEST_NET)
    # both: constructed (nothing is contacted until it is started)
    server = KiwiSpecServer(gate_config(allow_hardware=True), hardware=True)
    assert server.kiwispec.spec.host == TEST_NET


def test_main_exits_on_a_non_loopback_config(tmp_path):
    cfg = tmp_path / "k.json"
    cfg.write_text(
        json.dumps(
            {
                "listen": "127.0.0.1:0",
                "spectrograph": {"host": TEST_NET},
                "camera": {"host": TEST_NET},
                "telescopes": ["T1"],
            }
        )
    )
    with pytest.raises(SystemExit) as exc:
        main(["--config", str(cfg)])
    assert exc.value.code == 2


def test_unknown_config_keys_are_rejected():
    with pytest.raises(ValueError, match="unknown"):
        KiwiSpecConfig.from_dict(
            {"spectrograph": {"host": "127.0.0.1"}, "camera": {"host": "127.0.0.1"}, "x": 1}
        )
    with pytest.raises(ValueError, match=r"missing required key\(s\) telescopes"):
        KiwiSpecConfig.from_dict(
            {"spectrograph": {"host": "127.0.0.1"}, "camera": {"host": "127.0.0.1"}}
        )


def test_example_config_loads_and_is_loopback():
    from pathlib import Path

    path = Path(__file__).parents[2] / "deploy" / "kiwispec.example.json"
    config = KiwiSpecConfig.from_dict(json.loads(path.read_text()))
    server = KiwiSpecServer(config)
    assert server.kiwispec.spec.host == "127.0.0.1"


# -- MINERVA: iodine only (JDE 2026-10-31) --------------------------------------------


async def test_minerva_is_iodine_only(sim):
    """No ThAr or fiber-flat lamp, and the slit-flat LED is off until confirmed:
    the shipped configs refuse those frames, and /status says what is left."""
    from pathlib import Path

    root = Path(__file__).parents[2]
    for path in (
        root / "sites/minerva/kiwispec.example.json",
        root / "deploy/kiwispec.example.json",
    ):
        shipped = KiwiSpecConfig.from_dict(json.loads(path.read_text()))
        assert shipped.lamp_frames == [] and shipped.slit_flat_led is False, path
        assert shipped.frame_kinds() == ["science", "dark", "bias"], path
    server = await KiwiSpecServer(service_config(sim, lamp_frames=[], slit_flat_led=False)).start(
        status_loop=False
    )
    try:
        async with httpx.AsyncClient(base_url=server.url, timeout=10) as http:
            for kind, why in (("thar", "no ThAr lamp"), ("fiberflat", "no fiber-flat lamp")):
                r = await http.post("/expose", json={"kind": kind, "exptime": 1.0})
                assert r.status_code == 400 and why in r.json()["error"], r.text
                r = await http.post("/calibrate", json={"frames": [{"kind": kind, "exptime": 1}]})
                assert r.status_code == 400 and "iodine only" in r.json()["error"]
            r = await http.post("/expose", json={"kind": "slitflat", "exptime": 1.0})
            assert r.status_code == 400 and "slit-flat LED" in r.json()["error"]
            r = await http.post("/configure", json={"led": True})
            assert r.status_code == 400 and "slit_flat_led" in r.json()["error"]
            status = (await http.get("/status")).json()
            assert status["frame_kinds"] == ["science", "dark", "bias"]
            job = await run_job(
                http, "/calibrate", {"frames": [{"kind": "bias", "exptime": 0, "n": 1}]}
            )
            assert job["state"] == "done", job
        assert not sim.led_on
    finally:
        await server.stop()


def test_lamp_frames_are_checked():
    base = {
        "spectrograph": {"host": "127.0.0.1"},
        "camera": {"host": "127.0.0.1"},
        "telescopes": ["T1"],
    }
    with pytest.raises(ValueError, match="lamp_frames"):
        KiwiSpecConfig.from_dict({**base, "lamp_frames": ["neon"]})
    with pytest.raises(ValueError, match="slit_flat_led"):
        KiwiSpecConfig.from_dict({**base, "slit_flat_led": "yes"})
    assert KiwiSpecConfig.from_dict({**base, "lamp_frames": ["thar"]}).frame_kinds() == [
        "science",
        "thar",
        "dark",
        "bias",
    ]


async def test_the_ccd_setpoint_is_sent_at_every_connection(http, sim):
    """The setpoint and SI's Operational Temp go to the camera's RAM (1045)
    with the readout set-up, before the first frame; the CCD regulates there."""
    job = await run_job(http, "/expose", {"kind": "bias", "count": 1})
    assert job["state"] == "done", job
    assert sim.config_params == {
        "CCD Temperature Setpoint": si_temp_raw(-80.0),
        "Operational Temp": si_temp_raw(-75.0),
    }
    assert sim.ccd_temp() == pytest.approx(-80.0, abs=0.06)


async def test_an_unknown_configuration_parameter_is_refused(sim):
    cam = SICameraClient("127.0.0.1", sim.camera_port, command_timeout=1.0)
    try:
        with pytest.raises(KiwiSpecError, match="6003"):
            await cam.set_config_param("Temperature Setpoint", 1931)
        assert sim.config_params == {}
    finally:
        await cam.close()


def test_si_temperatures_are_tenths_of_a_kelvin():
    assert si_temp_raw(-80.0) == 1931 and si_temp_raw(-90.15) == 1830
    assert si_temp_raw(-75.0) == 1981


@pytest.mark.parametrize(
    ("over", "error"),
    [
        ({"ccd_setpoint": -80.0, "ccd_temp_max": -85.0}, "inside ccd_temp_min"),
        ({"ccd_setpoint": -80.0, "ccd_operational_temp": -82.0}, "above ccd_setpoint"),
    ],
)
def test_ccd_temperature_settings_are_checked(sim, over, error):
    with pytest.raises(ValueError, match=error):
        service_config(sim, **over)


async def test_the_simulators_expmeter_log_is_bounded(sim):
    """Night 2026-11-21: the simulated KiwiSpec PC runs inside the rehearsal
    all night; its exposure-meter readings are kept bounded."""
    cap = sim.expmeter_readings.maxlen
    assert cap is not None and cap <= 10_000
    for i in range(cap + 500):
        sim.expmeter_readings.append((float(i), 1.0))
    assert len(sim.expmeter_readings) == cap and sim.expmeter_readings[-1][0] == cap + 499


# -- the spectrograph PC's server: reachable or not (docs/kiwispec.md) -----------------


async def test_a_slow_refresh_outlasts_the_clients_plain_timeout(make_rig):
    """MINERVA 2026-12-04: each legacy command is a new connection through
    the tunnel (1-2 s), so ``/status?refresh=1`` took 8-15 s, past
    KiwiSpecRemote's 10 s timeout: every recovery check ended in a
    ReadTimeout, healthy server or not. A refresh waits ``refresh_timeout``,
    and the sequencer's recovery check passes and marks it up."""
    sim = await KiwiSpecSim(SimConfig(**FAST, latency=2.0)).start()
    cfg = service_config(sim, status_timeout=20.0)
    cfg.spectrograph.max_reply_timeout = 5.0
    server = await KiwiSpecServer(cfg).start(status_loop=False)
    try:
        remote = KiwiSpecRemote(server.url)
        t0 = time.monotonic()
        st = await remote.status(refresh=True)
        assert time.monotonic() - t0 > remote.timeout  # longer than the plain timeout
        assert st["alarms"] == [] and st["server_unreachable"] is None
        rig = make_rig(seq=dict(spectrograph_recovery_interval=1.0))
        seq = rig.sequencer
        seq.spectrograph = remote
        seq._spectrograph_mark_down("3 faults in a row")
        async with asyncio.timeout(120):
            while seq.spectrograph_down is not None:
                await asyncio.sleep(0.5)
        [check] = rig.timeline.events("spectrograph_check", "seq")
        assert check.detail["ok"] is True
        assert rig.timeline.events("spectrograph_up", "seq")
    finally:
        await server.stop()
        await sim.stop()


async def test_an_unreachable_server_is_told_apart_from_its_alarms(sim, service):
    k = service.kiwispec
    await k.refresh()
    assert k.server_unreachable is None
    # An alarm the server reports (here the CCD): it answers, it is up.
    sim.set_fault("ccd_warm")
    await k.refresh()
    assert k.alarms() and k.server_unreachable is None
    sim.set_fault("ccd_warm", False)
    # Every connection reset (MINERVA 2026-12-04: [Errno 104]).
    sim.set_fault("reset")
    await k.refresh()
    assert "KiwiSpecProtocolError" in k.server_unreachable
    assert "reset by peer" in k.server_unreachable
    since = k.server_unreachable_since
    assert since is not None
    await k.refresh()
    assert k.server_unreachable_since == since  # since the first
    sim.set_fault("reset", False)
    # A connection closed with no reply is the server's "fail": an answer.
    sim.set_fault("drop")
    await k.refresh()
    assert k.server_unreachable is None
    sim.set_fault("drop", False)
    # Its listener gone: refused.
    await sim.crash()
    await k.refresh()
    assert "KiwiSpecUnreachable" in k.server_unreachable
    st = k.status()
    assert st["server_unreachable"] == k.server_unreachable and st["alarms"]
    await sim.restart("spec", downtime=0.0)
    await k.refresh()
    assert k.server_unreachable is None and k.server_unreachable_since is None
    assert k.alarms() == []


class _Reads:
    """A spectrograph-server client whose status reads fail as told."""

    def __init__(self, **errors):
        self.errors = errors

    async def _do(self, name, value):
        await asyncio.sleep(0)
        if name in self.errors:
            raise self.errors[name]
        return value

    async def cell_heater_temp(self):
        return await self._do("cell_heater_temp", 55.0)

    async def cell_heater_get_set_temp(self):
        return await self._do("cell_heater_get_set_temp", 55.0)

    async def stage_position(self):
        from robofast.devices.kiwispec_client import StagePosition

        return await self._do("stage_position", StagePosition(11.0, "in"))

    async def spec_pressure(self):
        return await self._do("spec_pressure", 0.001)

    async def pump_pressure(self):
        return await self._do("pump_pressure", 1.0)


class _Ccd:
    async def ccd_temperature(self):
        return -90.0

    async def close(self):
        pass


def _kiwispec(spec) -> KiwiSpec:
    cfg = KiwiSpecConfig.from_dict(
        {
            "spectrograph": {"host": "127.0.0.1", "port": 1},
            "camera": {"host": "127.0.0.1", "port": 2},
            "telescopes": ["T1"],
            "flux_source": "none",
        }
    )
    return KiwiSpec(cfg, spec, _Ccd())


RESET = KiwiSpecProtocolError("x: connection lost: [Errno 104] Connection reset by peer")
READS = (
    "cell_heater_temp",
    "cell_heater_get_set_temp",
    "stage_position",
    "spec_pressure",
    "pump_pressure",
)


async def test_a_fail_reply_is_an_answer_not_an_unreachable_server():
    errors = {m: RESET for m in READS}
    k = _kiwispec(_Reads(**errors))
    await k.refresh()
    assert k.server_unreachable and "Errno 104" in k.server_unreachable
    # One read answers "fail" (i2stage_get_pos: fail): the server is up.
    k.spec = _Reads(**{**errors, "stage_position": KiwiSpecFailed("i2stage_get_pos: fail")})
    await k.refresh()
    assert k.server_unreachable is None
    assert any("i2stage_get_pos: fail" in a for a in k.alarms())
    # A timeout counts as no reply; one read answering does not.
    k.spec = _Reads(**{**errors, "spec_pressure": KiwiSpecTimeout("no reply within 5 s")})
    await k.refresh()
    assert k.server_unreachable
    k.spec = _Reads(stage_position=RESET)
    await k.refresh()
    assert k.server_unreachable is None


async def test_reads_the_aux_server_serves_do_not_judge_the_legacy_server():
    class Routed(_Reads):
        def routes_to_legacy(self, method):
            return method == "stage_position"

    k = _kiwispec(Routed(**{m: RESET for m in READS if m != "stage_position"}))
    await k.refresh()
    assert k.server_unreachable is None  # the stage (legacy) answered
    k.spec = Routed(stage_position=KiwiSpecUnreachable("cannot connect: refused"))
    await k.refresh()
    assert "stage: KiwiSpecUnreachable" in k.server_unreachable
    assert "heater" not in k.server_unreachable


async def test_a_refresh_that_runs_out_of_time_alarms_until_one_completes():
    class Slow(_Reads):
        delay = 30.0

        async def cell_heater_temp(self):
            await asyncio.sleep(self.delay)
            return 55.0

    spec = Slow()
    k = _kiwispec(spec)
    await k.refresh()
    assert "status refresh timed out" in k.alarms()
    assert "status refresh timed out" in k.server_unreachable
    spec.delay = 0.0
    await k.refresh()
    assert k.alarms() == [] and k.server_unreachable is None


async def test_spectrograph_pressure_high_is_its_own_frame_warning(http, sim, service):
    """A frame taken with the spectrograph above max_spec_pressure carries a
    pressure warning of its own (JDE 2026-12-07: separate from the heater's);
    at or below the limit, none."""
    k = service.kiwispec
    limit = k.config.max_spec_pressure
    k.readings["spec_pressure"] = {"value": 0.52, "at": time.time(), "ok_at": time.time()}
    job = await run_job(http, "/calibrate", {"frames": [{"kind": "bias", "n": 1}]})
    warns = job["results"][0]["warnings"]
    hit = [w for w in warns if w.startswith("spectrograph pressure 0.52 mbar")]
    assert hit == [f"spectrograph pressure 0.52 mbar > {limit} mbar"], warns
    assert not [w for w in hit if "iodine" in w or "heater" in w]
    k.readings["spec_pressure"] = {"value": limit, "at": time.time(), "ok_at": time.time()}
    job = await run_job(http, "/calibrate", {"frames": [{"kind": "bias", "n": 1}]})
    assert not [w for w in job["results"][0]["warnings"] if "spectrograph pressure" in w]
