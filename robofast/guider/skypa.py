"""The mount calibration from the live sky position angle (legacy's formula).

On MINERVA's alt-az CDK700s the sky turns on the guide camera as the
telescope moves: a mount calibration matrix measured on one star is wrong
on the next (onsky1210: T4's, measured at HD219623, was ~120 degrees off at
HIP111802 and every acquisition spiralled out). Legacy (``cdk700.py``,
the acquisition) computed the sky PA of the moment instead:

    skypa = parang + rotator_offset - rotator_position     (degrees)

with ``parang`` the parallactic angle (Robinshaw's ``parangle.pro``),
``rotator_offset`` the port's ``ROTATOROFFSET`` (``telescope_N.ini``) and
``rotator_position`` the rotator's angle. The star's offset from the
centre is then ``east = ps * (dx cos p + dy sin p)``,
``north = ps * (-dx sin p + dy cos p)``; so a mount move (east, north)
moves the star by ``-Rot(p) @ (east, north) / ps`` pixels: that is the
matrix here (checked against T4's measured calibration).
"""

from __future__ import annotations

import logging
import math
from typing import Any

import numpy as np

from robofast.guider.calibration import Calibration

log = logging.getLogger(__name__)

__all__ = ["LiveSkyPA", "parangle", "sky_pa_matrix"]


def parangle(ha_hours: float, dec_deg: float, lat_deg: float) -> float:
    """Legacy's parallactic angle (degrees)."""
    h = ha_hours * math.pi / 12.0
    d, lat = math.radians(dec_deg), math.radians(lat_deg)
    return -math.degrees(
        math.atan2(-math.sin(h), math.cos(d) * math.tan(lat) - math.sin(d) * math.cos(h))
    )


def altaz_offset_to_en(
    ha_hours: float, dec_deg: float, lat_deg: float, dalt: float, daz_sky: float
) -> tuple[float, float]:
    """A pointing correction in alt/az (arcsec: altitude, azimuth on the
    sky) as a mount offset (arcsec east, north) at hour angle ``ha_hours``,
    declination ``dec_deg``: where the mount must point instead, so the star
    lands on the fiber. A constant alt/az error (a pointing model off by a
    fixed amount) is the same correction at every target."""
    from robofast.pointing import altaz_to_hadec, hadec_to_altaz

    az, alt = (float(v) for v in hadec_to_altaz(ha_hours * 15.0, dec_deg, lat_deg))
    alt2 = alt + dalt / 3600.0
    az2 = az + daz_sky / 3600.0 / max(math.cos(math.radians(alt)), 1e-3)
    ha2, dec2 = (float(v) for v in altaz_to_hadec(az2, alt2, lat_deg))
    dha = (ha2 - ha_hours * 15.0 + 180.0) % 360.0 - 180.0
    return -dha * 3600.0 * math.cos(math.radians(dec_deg)), (dec2 - dec_deg) * 3600.0


def sky_pa_matrix(skypa_deg: float, plate_scale: float) -> np.ndarray:
    """Pixels the star moves per arcsec (east, north) of mount move."""
    p = math.radians(skypa_deg)
    c, s = math.cos(p), math.sin(p)
    return -np.array([[c, -s], [s, c]]) / plate_scale


class LiveSkyPA:
    """Reads the mount and the rotator (Alpaca, read-only) and makes the
    calibration of the moment. ``telescope`` and ``rotator`` are
    :class:`~robofast.alpaca_client.AlpacaDevice` s (or fakes with
    ``get``/``connect``)."""

    def __init__(
        self,
        telescope: Any,
        rotator: Any,
        *,
        rotator_offset: float,
        plate_scale: float,
        device: str = "mount",
        port: str = "",
        timeout: float = 5.0,
    ) -> None:
        self.telescope = telescope
        self.rotator = rotator
        self.rotator_offset = float(rotator_offset)
        self.plate_scale = float(plate_scale)
        self.device = device
        self.port = port
        self.timeout = timeout
        self.last: dict[str, float] | None = None

    async def open(self) -> None:
        for dev in (self.telescope, self.rotator):
            connect = getattr(dev, "connect", None)
            if connect is not None:
                try:
                    await connect(timeout=self.timeout)
                except Exception as exc:
                    log.warning("sky PA: connect %s: %s: %s", dev, type(exc).__name__, exc)

    async def read(self) -> dict[str, float]:
        t = self.timeout
        ra = float(await self.telescope.get("RightAscension", timeout=t))
        dec = float(await self.telescope.get("Declination", timeout=t))
        lst = float(await self.telescope.get("SiderealTime", timeout=t))
        lat = float(await self.telescope.get("SiteLatitude", timeout=t))
        rot = float(await self.rotator.get("MechanicalPosition", timeout=t))
        ha = (lst - ra + 12.0) % 24.0 - 12.0
        par = parangle(ha, dec, lat)
        skypa = (par + self.rotator_offset - rot) % 360.0
        return {
            "ra": ra,
            "dec": dec,
            "ha": ha,
            "lat": lat,
            "parang": par,
            "rotator": rot,
            "skypa": skypa,
        }

    async def calibration(self) -> Calibration | None:
        """The calibration of the moment (None if the mount or rotator
        cannot be read: the caller keeps what it has)."""
        try:
            v = await self.read()
        except Exception as exc:
            log.warning("sky PA: cannot read the mount/rotator: %s: %s", type(exc).__name__, exc)
            return None
        self.last = v
        return Calibration(
            self.device,
            self.port,
            sky_pa_matrix(v["skypa"], self.plate_scale).tolist(),
            units="arcsec",
            plate_scale=self.plate_scale,
            notes=(
                f"live sky PA {v['skypa']:.2f} = parang {v['parang']:.2f}"
                f" + offset {self.rotator_offset:.2f} - rotator {v['rotator']:.2f}"
            ),
            extra=dict(v),
        )
