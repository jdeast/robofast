"""The mount calibration from the live sky PA (robofast.guider.skypa).

onsky1210: T4's FAU mount calibration, measured on HD219623, was ~120
degrees wrong at HIP111802 (the alt-az field had turned) and every
acquisition spiralled out. Legacy's formula reproduces both nights' facts.
"""

from __future__ import annotations

import asyncio
import math

import numpy as np
import pytest

from robofast.guider.skypa import LiveSkyPA, parangle, sky_pa_matrix

LAT = 31.680407
#: T4 FAU, measured 2026-12-11 02:28 UTC on HD219623 (px per arcsec east, north).
MEASURED = np.array([[-0.596, -3.760], [3.679, -0.664]])


class _Dev:
    def __init__(self, values: dict[str, float]) -> None:
        self.values = values
        self.connected = False

    async def get(self, member: str, *, timeout: float) -> float:
        return self.values[member]

    async def connect(self, *, timeout: float) -> None:
        self.connected = True


def _live(ra_deg: float, dec: float, lst: float, rot: float) -> LiveSkyPA:
    tel = _Dev(
        {
            "RightAscension": ra_deg / 15,
            "Declination": dec,
            "SiderealTime": lst,
            "SiteLatitude": LAT,
        }
    )
    return LiveSkyPA(
        tel, _Dev({"MechanicalPosition": rot}), rotator_offset=102.88, plate_scale=0.265
    )


def test_parangle_meridian_and_sign() -> None:
    assert abs(parangle(0.0, 0.0, LAT)) < 1e-9
    assert parangle(1.0, 0.0, LAT) > 0 > parangle(-1.0, 0.0, LAT)


def test_matrix_reproduces_t4_measured_calibration() -> None:
    cal = asyncio.run(_live(349.17626, 53.21347, 0.3953, 327.3).calibration())
    assert cal is not None
    assert np.allclose(cal.m, MEASURED, atol=0.1)
    assert not cal.flip


def test_field_turn_at_hip111802_matches_the_failed_acquisition() -> None:
    # 02:41 UTC, rotator 332.4: the logged moves imply the true matrix was
    # the measured one turned by about -120 degrees.
    cal = asyncio.run(_live(339.69006, -20.62114, 0.6123, 332.4).calibration())
    assert cal is not None
    m = cal.m
    a = MEASURED[:, 0]
    b = m[:, 0]
    turn = np.degrees(np.arctan2(a[0] * b[1] - a[1] * b[0], a @ b))
    assert -130 < turn < -110


def test_unreadable_mount_keeps_the_old_calibration() -> None:
    live = _live(0, 0, 0, 0)
    live.telescope.values.pop("Declination")
    assert asyncio.run(live.calibration()) is None


def test_matrix_inverse_moves_star_onto_target() -> None:
    m = sky_pa_matrix(37.0, 0.265)
    off = np.array([120.0, -45.0])
    move = np.linalg.solve(m, off)
    assert np.allclose(m @ move, off)


def test_the_service_config_takes_sky_pa() -> None:
    from robofast.guider.service import GuiderServiceConfig

    cfg = GuiderServiceConfig.from_dict({"sky_pa": {"rotator_offset": 102.88, "refresh": 30}})
    assert cfg.sky_pa == {"rotator_offset": 102.88, "refresh": 30}


def test_regression_20261211_t2_pointing_offset_as_a_mount_offset():
    # T2 on Capella, 2026-12-11 05:05 UTC (HA -2.28 h, Dec +46.03, lat
    # 31.68): the guider had to move the mount 313.9" E, 212.2" N to put
    # the star on the fiber, i.e. alt -361.4", az (on the sky) -113.1".
    from robofast.guider.skypa import altaz_offset_to_en

    east, north = altaz_offset_to_en(-2.2834, 46.028, 31.680407, -361.4, -113.1)
    assert abs(east - 313.9) < 5 and abs(north - 212.2) < 5


def test_pointing_offset_round_trip_and_zero():
    from robofast.guider.skypa import altaz_offset_to_en
    from robofast.pointing import hadec_to_altaz

    assert altaz_offset_to_en(1.0, 20.0, 31.68, 0.0, 0.0) == pytest.approx((0.0, 0.0), abs=1e-6)
    ha, dec, lat = 2.5, -10.0, 31.68
    east, north = altaz_offset_to_en(ha, dec, lat, 120.0, -60.0)
    dha = -east / 3600.0 / math.cos(math.radians(dec))
    az0, alt0 = (float(v) for v in hadec_to_altaz(ha * 15.0, dec, lat))
    az1, alt1 = (float(v) for v in hadec_to_altaz(ha * 15.0 + dha, dec + north / 3600.0, lat))
    assert (alt1 - alt0) * 3600 == pytest.approx(120.0, abs=0.5)
    assert (az1 - az0) * 3600 * math.cos(math.radians(alt0)) == pytest.approx(-60.0, abs=0.5)


def test_pointing_offset_is_sent_in_moves_within_max_offset(monkeypatch):
    from types import SimpleNamespace

    from robofast.guider import service as svc

    moves = []

    class Mount:
        max_offset = 60.0

        async def move_by(self, e, n):
            moves.append((e, n))

    class Sky:
        async def read(self):
            return {"ha": -2.2834, "dec": 46.028, "lat": 31.680407, "ra": 5.3121}

    s = svc.GuiderService.__new__(svc.GuiderService)
    s.config = SimpleNamespace(
        sky_pa={"pointing_offset": [-361.4, -113.1], "pointing_offset_settle": 0}
    )
    s._offset_at = None
    s.sky_pa = Sky()
    s.guider = SimpleNamespace(mount=Mount())
    asyncio.run(s._apply_pointing_offset())
    assert len(moves) == 6 and all(abs(e) <= 60 and abs(n) <= 60 for e, n in moves)
    assert sum(e for e, _ in moves) == pytest.approx(313.9, abs=5)
    assert sum(n for _, n in moves) == pytest.approx(212.2, abs=5)


def test_the_guider_focuses_with_its_own_camera(monkeypatch, tmp_path):
    from types import SimpleNamespace

    import robofast.alpaca_client as ac
    import robofast.autofocus as afmod
    from robofast.guider import service as svc

    class Dev:
        def __init__(self, address, kind, number):
            self.where = (address, kind, number)

        async def connect(self, timeout):
            pass

    seen = {}

    class AF:
        def __init__(self, tel, cfg, focuser, *, exposer, store, key, event, **kw):
            seen.update(tel=tel, exptime=cfg.exptime, key=key, focuser=focuser.dev.where)
            self.exposer = exposer

        async def run(self, method, start=None):
            frame = await self.exposer(2.0)
            seen.update(method=method, shape=frame.shape)
            return afmod.AutofocusResult("t4", method, success=True, focus=24400.0)

    monkeypatch.setattr(ac, "AlpacaDevice", Dev)
    monkeypatch.setattr(afmod, "Autofocus", AF)

    class Cam:
        async def expose(self, t, roi, gain):
            return SimpleNamespace(data=np.zeros((1216, 1936)))

    s = svc.GuiderService.__new__(svc.GuiderService)
    s.config = SimpleNamespace(
        autofocus={
            "focuser": "127.0.0.1:11124/0",
            "store": str(tmp_path / "f.json"),
            "exptime": 3,
            "config": {"optics": {"f_ratio": 6.5, "pixel_size": 5.86, "pixel_scale": 0.265}},
        },
        scope="t4",
        port="fau",
        sky_pa=None,
    )
    s._af_focuser, s.sky_pa, s._offset_at = None, None, None
    s.guider = SimpleNamespace(
        camera=Cam(), _acq_roi=lambda: None, config=SimpleNamespace(gain=None)
    )
    out = asyncio.run(s.autofocus({}))
    assert out["success"] and out["focus"] == 24400.0 and out["method"] == "vcurve"
    assert seen["focuser"] == ("127.0.0.1:11124", "focuser", 0) and seen["key"] == "t4/fau/-"
    assert seen["exptime"] == 3.0 and seen["shape"] == (1216, 1936)
    # The target's guide exposure lengthens the focus frames, never shortens
    # them (onsky 2026-12-11: HIP35191's 0.01 s found nothing defocused).
    asyncio.run(s.autofocus({"target_exptime": 0.01}))
    assert seen["exptime"] == 3.0
    asyncio.run(s.autofocus({"target_exptime": 4.5}))
    assert seen["exptime"] == 4.5


def test_regression_20261211_autofocus_puts_the_pointing_offset_on_first(monkeypatch, tmp_path):
    """onsky 2026-12-11 23:09 MST: T2's first FAU autofocus (HIP25119) saw
    0 stars at all 9 positions: it ran before POST /start, and the 6' pointing
    offset went on only in the acquisition. Autofocus now puts it on before
    its first frame, and the acquisition at the same pointing does not add it
    again; a new slew gets it afresh."""
    from types import SimpleNamespace

    import robofast.alpaca_client as ac
    import robofast.autofocus as afmod
    from robofast.guider import service as svc

    log = []

    class Mount:
        max_offset = 600.0
        ra, dec = 5.3121, 46.028

        async def move_by(self, e, n):
            log.append("move")
            self.ra += e / 3600 / 15 / math.cos(math.radians(self.dec))
            self.dec += n / 3600

    mount = Mount()

    class Sky:
        async def read(self):
            return {"ha": -2.2834, "dec": mount.dec, "lat": 31.680407, "ra": mount.ra}

    class Dev:
        def __init__(self, *a):
            pass

        async def connect(self, timeout):
            pass

    class AF:
        def __init__(self, *a, exposer, **k):
            self.exposer = exposer

        async def run(self, method, start=None):
            await self.exposer(2.0)
            return afmod.AutofocusResult("t2", method, success=True, focus=16500.0)

    class Cam:
        async def expose(self, t, roi, gain):
            log.append("expose")
            return SimpleNamespace(data=np.zeros((4, 4)))

    monkeypatch.setattr(ac, "AlpacaDevice", Dev)
    monkeypatch.setattr(afmod, "Autofocus", AF)
    s = svc.GuiderService.__new__(svc.GuiderService)
    s.config = SimpleNamespace(
        autofocus={
            "focuser": "127.0.0.1:11122/0",
            "store": str(tmp_path / "f.json"),
            "config": {"optics": {"f_ratio": 6.5, "pixel_size": 5.86, "pixel_scale": 0.265}},
        },
        scope="t2",
        port="fau",
        sky_pa={"pointing_offset": [-361.4, -113.1], "pointing_offset_settle": 0},
    )
    s._af_focuser, s._offset_at, s.sky_pa = None, None, Sky()
    s.guider = SimpleNamespace(
        mount=mount, camera=Cam(), _acq_roi=lambda: None, config=SimpleNamespace(gain=None)
    )
    asyncio.run(s.autofocus({}))
    assert log == ["move", "expose"]  # on target before the first frame
    asyncio.run(s._apply_pointing_offset())  # the acquisition's pre_acquire
    assert log == ["move", "expose"]  # not twice at one pointing
    mount.ra, mount.dec = 2.1196, 23.4624  # the next target
    asyncio.run(s._apply_pointing_offset())
    assert log == ["move", "expose", "move"]
