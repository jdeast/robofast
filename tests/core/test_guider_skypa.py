"""The mount calibration from the live sky PA (robofast.guider.skypa).

onsky1210: T4's FAU mount calibration, measured on HD219623, was ~120
degrees wrong at HIP111802 (the alt-az field had turned) and every
acquisition spiralled out. Legacy's formula reproduces both nights' facts.
"""

from __future__ import annotations

import asyncio

import numpy as np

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
        {"RightAscension": ra_deg / 15, "Declination": dec, "SiderealTime": lst, "SiteLatitude": LAT}
    )
    return LiveSkyPA(tel, _Dev({"MechanicalPosition": rot}), rotator_offset=102.88, plate_scale=0.265)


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
