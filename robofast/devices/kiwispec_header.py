"""The KiwiSpec raw frame's header: robofast's keywords, the site keyword
map, and the read-only sources behind them.

:class:`~robofast.devices.kiwispec_service.KiwiSpec` sends every frame's
header to the spectrograph PC's legacy ``spectrograph_server.py`` as JSON
(``{keyword: [value, comment]}``); the server merges it into SI Image's
file and then writes its own keywords from SI Image's cards (DATE-OBS, JD,
EXPTIME, MEXPTIME, CCD-TEMP, SET-TEMP, BACKTEMP, the binning and subframe,
and the camera's settings: :data:`SERVER_KEYWORDS`). This module builds the
JSON (:func:`build`), with robofast's own keyword names, then renames it
through the site's keyword map (:func:`apply_map`). docs/kiwispec.md, "The
header", has the whole list and where each value comes from.

Where the values come from
--------------------------
* The frame itself (the service's result): ``IMAGETYP``, ``OBJECT``, the
  iodine cell and stage, the flux record, ``FLUXMID`` and ``FLUXMIDn``,
  ``SPECPRES``, ``PUMPPRES``, ``GAIN``/``RDNOISE``, ``CCDMODE`` (the SI
  readout mode the service sets), the thermal enclosure (``ENCSETP``...,
  ``TEMPEnn``).
* The service's config (:class:`HeaderConfig`, the ``header`` section; and
  ``site``): ``INSTRUME``, ``DETECTOR``, ``XPIXSZ``/``YPIXSZ``, ``FIBER``,
  ``OBSERVER``, ``SWCREATE`` (the camera software's version string, as
  legacy wrote it), ``SITELAT``/``SITELONG``/``SITEELEV``. ``ROBOVER`` is
  robofast's own version. No value is a literal here.
* The expose request's ``header`` (:func:`parse_request`): per telescope, a
  snapshot the sequencer takes as the exposure starts -- the target's name
  (``OBJECTn``, verbatim), the guider's state (``FAUSTATn``) and fiber
  position (``XFIBERn``/``YFIBERn``; the star's offset from it,
  ``XFIBOFFn``/``YFIBOFFn``, and the fiber focus offset, ``DEFOCUSn``),
  the mount (``TELRAn``/``TELDECn``,
  ``ALTn``/``AZn``, ``LST``), focuser, rotator, M3 port, pointing model,
  the OTA's temperatures and fans, and the telescope's optics (``APTDIA``,
  ``APTAREA``, ``FOCALLEN``). The KiwiSpec service never talks to a
  telescope.
* Computed here at the exposure's start: ``AIRMASSn``, ``HAn`` (the
  target's hour angle), ``PARANGn``, the Sun and Moon (``SUNALT``,
  ``MOONRA``/``MOONDEC``/``MOONILLU``, ``MOONSEPn``; astropy, offline).
* Read-only sources (:class:`Sources`, ``header.sources``), read while the
  shutter is open: the weather server's status JSON (``GET``; any field
  of any weather source, e.g. the cloud sensors), the Aqawan servers'
  ``Action("Status")`` (``AQ*``, ``DOOR*``, ``HRTBEAT*``, ``PANELDR*``,
  ``PANLTMP*``, ``INHUMID*``), the PDU servers' ``Action("Status")``
  (outlet states: ``PUMPON``, ``PUMPVALV``, ``VENTVALV``, ``EXPMETER``,
  ``LEDLAMP``), and the PT100 logs (``TEMPA1``..``TEMPD4``: the last line
  of ``<dir>/<night>/temp.<A-D>.<1-4>.log``, the files legacy ``PT100.py``
  writes on another host; read from a mount or over ssh, like the thermal
  enclosure's log). Nothing here commands, switches or signals anything:
  the Alpaca readers can only connect and ask for ``Status``
  (:class:`StatusReader`), and the log readers only read files.

A header value never fails a spectrum: a source that is not configured
gives no keyword; one that is configured but fails (or is stale) gives
``UNKNOWN``, with a log line.

The keyword map
---------------
robofast keeps its own keyword names (the default, no map: the header
is written with them). A site may rename them as they are written
(``header.keyword_map``): ``{robofast name: site name}``, or ``{robofast
name: {"name": site name, "convert": conversion, "comment": text}}``, or
``{robofast name: null}`` to leave a keyword out. A per-telescope keyword
is mapped by its stem with ``{n}`` (``"MOONSEP{n}": "MOONDIS{n}"``).
Conversions (:data:`CONVERSIONS`): ``mps_to_mph`` (wind), ``deg_to_dms``
(``31:40:49.5``), ``hours_to_hms`` (``23 57 37.855``), ``str``. MINERVA's
map gives legacy minerva-control's names, units and formats
(``sites/minerva/kiwispec.example.json``).
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import json
import logging
import math
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

UNKNOWN = "UNKNOWN"

#: Keywords the legacy ``spectrograph_server.py`` writes itself after merging
#: the JSON, from SI Image's own cards (08b3811 ``write_header_done``): any
#: JSON value for them is overwritten. The simulator writes them too, so a
#: test notices if they vanish.
SERVER_KEYWORDS = (
    "DATE-OBS",
    "JD",
    "MEXPTIME",
    "EXPTIME",
    "SET-TEMP",
    "CCD-TEMP",
    "BACKTEMP",
    "XBINNING",
    "YBINNING",
    "XORGSUBF",
    "YORGSUBF",
    "SHUTTER",
    "XIRQA",
    "COOLER",
    "CONCLEAR",
    "DSISAMP",
    "ANLGATT",
    "PORT1OFF",
    "PORT2OFF",
    "TDIDELAY",
    "CMDTRIG",
    "ADCOFF1",
    "ADCOFF2",
    "MODEL",
    "HWREV",
    "SERIALP",
    "SERIALSP",
    "SERIALS",
    "PARALP",
    "PARALSP",
    "PARALS",
    "PARDLY",
    "NPORTS",
    "SHUTDLY",
)

#: Legacy FAUSTAT meanings (minerva-control control.py: INACTIVE -- not
#: requested for spectroscopy; FAILED -- requested, has failed; ACQUIRING --
#: requested, still acquiring; GUIDING -- requested and guiding), from the
#: guider loop's state (:data:`robofast.guider.loop.STATES`) or
#: ``"dropped"`` (the sequencer dropped it from the feed).
FAUSTAT = {
    "idle": "INACTIVE",
    "stopped": "INACTIVE",
    "locating": "ACQUIRING",
    "acquiring": "ACQUIRING",
    "lost": "ACQUIRING",
    "guiding": "GUIDING",
    "failed": "FAILED",
    "dropped": "FAILED",
}

#: The per-telescope snapshot the expose request's ``header.telescopes``
#: may carry (:func:`parse_request`): field -> kind. Units: degrees, hours
#: (``lst``), mm (optics), C; ``focuser`` as the focuser reports it.
TELESCOPE_FIELDS: dict[str, str] = {
    "object": "str",
    "guide_state": "str",
    "fiber_x": "num",
    "fiber_y": "num",
    "fiber_dx": "num",
    "fiber_dy": "num",
    "defocus_mm": "num",
    "fiber_focus_offset": "num",
    "ra_j2000": "num",
    "dec_j2000": "num",
    "alt": "num",
    "az": "num",
    "lst": "num",
    "focuser": "num",
    "rotator_mech": "num",
    "rotator_position": "num",
    "port": "any",
    "pointing_model": "str",
    "m1_temp": "num",
    "m2_temp": "num",
    "m3_temp": "num",
    "ambient_temp": "num",
    "backplate_temp": "num",
    "fans_on": "bool",
    "aperture": "num",
    "area": "num",
    "focal_length": "num",
}

#: Weather keywords with a robofast unit: a source field mapped to one of
#: these is converted from its ``unit`` (:func:`robofast.weather_sources.convert`).
WEATHER_UNITS: dict[str, tuple[str, str]] = {
    "AMBTEMP": ("degC", "Outside temperature (C)"),
    "DEWPOINT": ("degC", "Dew point (C)"),
    "PRESSURE": ("hPa", "Outside pressure (hPa = mbar)"),
    "WINDSPD": ("m/s", "Wind speed (m/s)"),
    "WINDGUST": ("m/s", "Wind gust speed (m/s)"),
    "WINDDIR": ("deg", "Wind direction (deg E of N)"),
    "HUMIDITY": ("percent", "Outside relative humidity (%)"),
}

#: Keywords legacy always wrote as ``UNKNOWN``: written so too unless a
#: source fills them (a weather field may name ``ATM_PRES``, for instance).
PLACEHOLDERS: dict[str, str] = {
    "ATM_PRES": "Atmospheric Pressure (mbar)",
    "SFOCPOS": "KiwiSpec Focus Stage Position",
    "SN": "Instrument SN",
    "SPECHMID": "Spectrograph Room Humidity (%)",
}


# -- conversions and the keyword map -------------------------------------------------


def _mps_to_mph(v: float) -> float:
    return round(v / 0.44704, 2)


def _deg_to_dms(v: float) -> str:
    sign = "-" if v < 0 else ""
    tenths = round(abs(v) * 36000)
    d, rem = divmod(tenths, 36000)
    m, s = divmod(rem, 600)
    return f"{sign}{d}:{m:02d}:{s / 10:04.1f}"


def _hours_to_hms(v: float) -> str:
    ms = round((v % 24.0) * 3600000) % (24 * 3600000)
    h, rem = divmod(ms, 3600000)
    m, s = divmod(rem, 60000)
    return f"{h:02d} {m:02d} {s / 1000:06.3f}"


#: Keyword-map conversions: name -> (function of a number or bool, unit in
#: the robofast comment, unit in the site's comment).
CONVERSIONS: dict[str, tuple[Callable[[Any], Any], str | None, str | None]] = {
    "mps_to_mph": (_mps_to_mph, "m/s", "mph"),
    "deg_to_dms": (_deg_to_dms, None, None),
    "hours_to_hms": (_hours_to_hms, "hours", None),
    "str": (str, None, None),
}


@dataclass(frozen=True)
class MapEntry:
    #: The site's name (None: the keyword is left out).
    name: str | None
    convert: str | None = None
    comment: str | None = None


_KEY = re.compile(r"^[A-Z0-9_-]{1,8}$")


def _check_name(name: str, what: str) -> None:
    probe = name.replace("{n}", "9")
    if not _KEY.match(probe):
        raise ValueError(f"keyword_map: {what} {name!r} is not a FITS keyword (A-Z0-9_-, <= 8)")


def parse_keyword_map(d: Any) -> dict[str, MapEntry]:
    """A ``keyword_map`` (module doc), checked: names are FITS keywords,
    conversions known, no two robofast names give one site name."""
    if d is None:
        return {}
    if not isinstance(d, dict):
        raise ValueError("keyword_map: {robofast name: site name | {name, convert?} | null}")
    out: dict[str, MapEntry] = {}
    for key, v in d.items():
        if key.startswith("_"):
            continue
        _check_name(key, "robofast name")
        if v is None:
            out[key] = MapEntry(None)
            continue
        if isinstance(v, str):
            v = {"name": v}
        if not isinstance(v, dict) or not isinstance(v.get("name"), str):
            raise ValueError(f"keyword_map[{key!r}]: a name, null or {{name, convert?, comment?}}")
        extra = set(v) - {"name", "convert", "comment"}
        if extra:
            raise ValueError(f"keyword_map[{key!r}]: unknown keys {sorted(extra)}")
        _check_name(v["name"], "site name")
        if ("{n}" in key) != ("{n}" in v["name"]):
            raise ValueError(f"keyword_map[{key!r}]: both names or neither need {{n}}")
        conv = v.get("convert")
        if conv is not None and conv not in CONVERSIONS:
            raise ValueError(f"keyword_map[{key!r}]: convert one of {sorted(CONVERSIONS)}")
        out[key] = MapEntry(v["name"], conv, v.get("comment"))
    names = [e.name for e in out.values() if e.name is not None]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise ValueError(f"keyword_map: several robofast names map to {dup}")
    return out


def _lookup(key: str, kmap: dict[str, MapEntry]) -> tuple[MapEntry | None, str | None]:
    """The map entry for ``key`` and the telescope digit it carries (for
    ``{n}`` entries)."""
    if key in kmap:
        return kmap[key], None
    m = re.match(r"^(.*?)(\d+)$", key)
    if m:
        e = kmap.get(m.group(1) + "{n}")
        if e is not None:
            return e, m.group(2)
    return None, None


def apply_map(header: dict[str, list[Any]], kmap: dict[str, MapEntry]) -> dict[str, list[Any]]:
    """``header`` with the site's names, conversions and comments (module
    doc). A conversion that fails writes ``UNKNOWN`` (logged); a name two
    keywords would share keeps the first (logged)."""
    if not kmap:
        return header
    out: dict[str, list[Any]] = {}
    for key, (value, comment) in header.items():
        e, n = _lookup(key, kmap)
        if e is None:
            name, v, c = key, value, comment
        elif e.name is None:
            continue
        else:
            name = e.name if n is None else e.name.replace("{n}", n)
            v, c = value, comment
            if e.convert is not None and _convertible(value):
                fn, src, dst = CONVERSIONS[e.convert]
                try:
                    v = fn(value)
                except (TypeError, ValueError, OverflowError) as exc:
                    log.warning(
                        "header %s: %s(%r) failed (%s): UNKNOWN", key, e.convert, value, exc
                    )
                    v = UNKNOWN
                if src and dst:
                    c = c.replace(f"({src})", f"({dst})")
            if e.comment is not None:
                c = e.comment.replace("{n}", n or "")
        if name in out:
            log.warning("header: %s and another keyword both map to %s: kept the first", key, name)
            continue
        out[name] = [v, c]
    return out


def _convertible(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)


# -- config -------------------------------------------------------------------------


@dataclass
class WeatherField:
    #: ``<source>.<field>`` in the weather server's status, or
    #: ``<source>.@time`` (the source's own time, UTC).
    source: str
    field: str
    #: The field's unit as the source reports it (for the keywords of
    #: :data:`WEATHER_UNITS`: converted to robofast's).
    unit: str | None = None
    comment: str | None = None


@dataclass
class HeaderConfig:
    """The ``header`` section of the KiwiSpec service's config (module doc).

    Detector and instrument values are the spectrograph's own; anything
    left None is ``UNKNOWN`` in the header (``camera_software`` None sends
    no ``SWCREATE`` at all, so the camera software's own card, if it writes
    one, stands)."""

    instrument: str | None = None
    detector: str | None = None
    #: Pixel width and height (microns, after binning).
    pixel_size: tuple[float, float] | None = None
    fiber: str | None = None
    observer: str | None = None
    #: The camera software's version string (``SWCREATE``; MINERVA: SI Image's).
    camera_software: str | None = None
    keyword_map: dict[str, MapEntry] = field(default_factory=dict)
    #: ``{"url": status JSON, "timeout"?: s, "fields": {keyword: {"from":
    #: "src.field", "unit"?, "comment"?}}}``.
    weather: dict[str, Any] | None = None
    #: ``{dome digit: "host:port"}`` of robofast Aqawan Alpaca servers.
    aqawans: dict[str, str] = field(default_factory=dict)
    #: ``{keyword: {"address": "host:port", "outlet": name, "comment"?}}``
    #: (robofast PDU Alpaca servers; read only).
    pdu: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: The PT100 logs (:class:`PT100Config` as a dict).
    pt100: dict[str, Any] | None = None
    #: Bound on reading every source (s).
    source_timeout: float = 15.0

    @classmethod
    def from_dict(cls, d: Any) -> HeaderConfig:
        if d is None:
            return cls()
        if not isinstance(d, dict):
            raise ValueError("header: an object")
        d = {k: v for k, v in d.items() if not k.startswith("_")}
        known = {f.name for f in dataclasses.fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"header: unknown keys {sorted(unknown)}")
        d["keyword_map"] = parse_keyword_map(d.get("keyword_map"))
        ps = d.get("pixel_size")
        if ps is not None:
            if not (isinstance(ps, list | tuple) and len(ps) == 2):
                raise ValueError("header.pixel_size: [x, y] microns, or null")
            d["pixel_size"] = (float(ps[0]), float(ps[1]))
        cfg = cls(**d)
        cfg.weather_fields()  # fail at load
        for digit, addr in cfg.aqawans.items():
            if not re.fullmatch(r"\d", str(digit)) or not isinstance(addr, str):
                raise ValueError("header.aqawans: {dome digit: 'host:port'}")
        for kw, spec in cfg.pdu.items():
            _check_name(kw, "pdu keyword")
            if not isinstance(spec, dict) or not spec.get("address") or not spec.get("outlet"):
                raise ValueError(f"header.pdu[{kw!r}]: {{address, outlet, comment?}}")
        if cfg.pt100 is not None:
            PT100Config.from_dict(cfg.pt100)
        if not cfg.source_timeout > 0:
            raise ValueError("header.source_timeout must be > 0")
        return cfg

    def weather_fields(self) -> dict[str, WeatherField]:
        w = self.weather
        if w is None:
            return {}
        if not isinstance(w, dict) or not w.get("url"):
            raise ValueError("header.weather: {url, timeout?, fields}")
        extra = set(w) - {"url", "timeout", "fields", "_note"}
        if extra:
            raise ValueError(f"header.weather: unknown keys {sorted(extra)}")
        from robofast.weather_sources import UNITS

        out = {}
        for kw, spec in (w.get("fields") or {}).items():
            _check_name(kw, "weather keyword")
            if not isinstance(spec, dict) or "." not in str(spec.get("from", "")):
                raise ValueError(f"header.weather.fields[{kw!r}]: {{from: 'source.field', ...}}")
            src, fld = str(spec["from"]).split(".", 1)
            unit = spec.get("unit")
            if kw in WEATHER_UNITS and unit is not None:
                if unit not in UNITS or UNITS[unit][0] != UNITS[WEATHER_UNITS[kw][0]][0]:
                    raise ValueError(
                        f"header.weather.fields[{kw!r}]: unit {unit!r} cannot be"
                        f" converted to {WEATHER_UNITS[kw][0]}"
                    )
            out[kw] = WeatherField(src, fld, unit, spec.get("comment"))
        return out


# -- the request's per-telescope snapshot ---------------------------------------------


def parse_request(d: Any, telescopes: list[str]) -> dict[str, dict[str, Any]]:
    """An expose request's ``header`` (``{"telescopes": {name: {field:
    value}}}``): only configured telescopes (else ValueError). An unknown
    field or a value of the wrong kind is left out with a log line: a
    header value never fails a spectrum."""
    if d is None:
        return {}
    if not isinstance(d, dict) or not isinstance(d.get("telescopes", {}), dict):
        raise ValueError("header must be {telescopes: {name: {field: value}}}")
    extra = set(d) - {"telescopes"}
    if extra:
        raise ValueError(f"header: unknown keys {sorted(extra)}")
    out: dict[str, dict[str, Any]] = {}
    for tel, snap in (d.get("telescopes") or {}).items():
        if tel not in telescopes:
            raise ValueError(f"header: {tel!r} is not a configured telescope ({telescopes})")
        if not isinstance(snap, dict):
            raise ValueError(f"header.telescopes[{tel!r}] must be an object")
        one: dict[str, Any] = {}
        for key, value in snap.items():
            kind = TELESCOPE_FIELDS.get(key)
            if kind is None:
                log.warning("header.telescopes[%r]: unknown field %r left out", tel, key)
                continue
            if value is None:
                continue
            ok = (
                (kind == "str" and isinstance(value, str) and len(value) <= 68)
                or (kind == "bool" and isinstance(value, bool))
                or (
                    kind == "num"
                    and isinstance(value, int | float)
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                )
                or (kind == "any" and isinstance(value, str | int) and not isinstance(value, bool))
            )
            if not ok:
                log.warning(
                    "header.telescopes[%r].%s %r: left out (not a %s)", tel, key, value, kind
                )
                continue
            one[key] = value
        out[str(tel)] = one
    return out


# -- sky values -----------------------------------------------------------------------


def sky_values(site: dict[str, float] | None, when: datetime.datetime) -> dict[str, Any]:
    """Sun altitude, Moon position and illuminated fraction at ``when``
    (:func:`robofast.registry.sun_and_moon`); {} without a site, or on
    failure (logged)."""
    if not site or site.get("latitude") is None or site.get("longitude") is None:
        return {}
    from robofast.registry import sun_and_moon

    try:
        v = sun_and_moon(
            {
                "latitude": float(site["latitude"]),
                "longitude": float(site["longitude"]),
                "elevation": float(site.get("elevation") or 0.0),
            },
            when,
        )
    except Exception as exc:
        log.warning("header: Sun and Moon not computed (%r): UNKNOWN", exc)
        return {}
    return {k: x[0] for k, x in v.items()}


def _sep(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    r1, d1, r2, d2 = map(math.radians, (ra1, dec1, ra2, dec2))
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(r1 - r2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def parallactic_angle(ha_hours: float, dec_deg: float, lat_deg: float) -> float:
    """The parallactic angle (deg) of a position at hour angle ``ha_hours``."""
    h, d, p = math.radians(ha_hours * 15.0), math.radians(dec_deg), math.radians(lat_deg)
    return math.degrees(
        math.atan2(math.sin(h), math.tan(p) * math.cos(d) - math.sin(d) * math.cos(h))
    )


# -- building the header ----------------------------------------------------------------


def _v(x: Any) -> Any:
    return UNKNOWN if x is None else x


def _round(x: Any, nd: int) -> Any:
    return round(x, nd) if isinstance(x, float) else x


def build(r: dict[str, Any], cfg: HeaderConfig | None = None) -> dict[str, list[Any]]:
    """The frame's header with robofast's names (module doc), from a frame
    result as :meth:`~robofast.devices.kiwispec_service.KiwiSpec._take`
    makes it; ``r["header_inputs"]`` (optional) has the request's snapshot,
    the sources' readings, the sky and the static values."""
    from robofast.devices.kiwispec_service import TARGET_KEYS, TEST_IMAGETYP

    cfg = cfg or HeaderConfig()
    inp = r.get("header_inputs") or {}
    h: dict[str, list[Any]] = {
        "IMAGETYP": (
            [TEST_IMAGETYP, "Test frame (rehearsal / dry run): not data"]
            if r.get("test")
            else [r["kind"], "Type of image"]
        ),
        "OBJECT": [r["object"], "Object name"],
        "EXPTERM": [r["ended_by"], "What ended the exposure (time/counts/stop)"],
        "FLUXSRC": [r["flux_source"], "Flux record for FLUXMID (fau/expmeter/none)"],
        "EXPFLUX": [_v(r["expmeter_counts"]), "Exposure meter flux during exposure in counts"],
        "FAUFLUX": [
            UNKNOWN if r["fau_counts"] is None else round(r["fau_counts"], 1),
            "Summed FAU fiber-aperture flux (relative)",
        ],
        "MEXPFLUX": [
            "NA" if r["target_counts"] is None else r["target_counts"],
            (
                "Maximum FAU fiber-aperture flux (relative)"
                if r.get("flux_record") == "fau"
                else "Maximum Exposure meter flux in counts"
            ),
        ],
        "FLUXMID": [_v(r["flux_midpoint_jd"]), "Flux-weighted mid exposure time (JD_UTC)"],
        "I2POSAF": [_v(r["iodine"]["mm"]), "Iodine Stage Actual Position (mm)"],
        "I2POSAS": [_v(r["iodine"]["name"]), "Iodine Stage Actual Position [string]"],
        "I2POSSS": [r["iodine"]["requested"], "Iodine Stage Set Position [string]"],
    }
    if r["iodine"].get("fixed"):
        h["I2FIXED"] = [r["iodine"]["fixed"], "Iodine stage not driven: position assumed"]
    h["FIBFEED"] = [",".join(r["telescopes"]) or "NONE", "Telescopes feeding the fiber"]
    if cfg.camera_software is not None:
        h["SWCREATE"] = [cfg.camera_software, "Name of the software that created the image"]
    h["ROBOVER"] = [_v(inp.get("robover")), "robofast version (control software)"]
    h["SIMULATE"] = [bool(r.get("simulated")), "Simulated spectrograph: no light"]
    h["SPECPRES"] = [_v(r.get("spec_pressure")), "Spectrograph pressure (mbar)"]
    if "pump_pressure" in r:
        h["PUMPPRES"] = [_v(r.get("pump_pressure")), "Vacuum pump pressure (mbar)"]
    h["GAIN"] = [_v(r.get("gain")), "Detector gain (e-/ADU), photon transfer 2016-19"]
    h["RDNOISE"] = [_v(r.get("read_noise")), "Detector read noise (e-)"]
    if "readout_mode" in r:
        h["CCDMODE"] = [_v(r.get("readout_mode")), "CCD Readout Mode (SI readout mode)"]
    if r.get("test"):
        h["TESTTYP"] = [r["kind"], "Frame type had this not been a test"]
    h["I2TEMPA"] = [_v(r.get("heater_temp")), "Iodine Cell Actual Temperature (C)"]
    h["I2TEMPS"] = [_v(r.get("heater_setpoint")), "Iodine Cell Set Temperature (C)"]
    if "thermal_enclosure" in r:  # configured (docs/kiwispec.md, "The thermal enclosure")
        from robofast.devices.kiwispec_service import ENCLOSURE_KEYS

        enc = r["thermal_enclosure"] or {}
        for key, field_, comment in ENCLOSURE_KEYS:
            h[key] = [_v(enc.get(field_)), comment]
        labels = inp.get("enclosure_labels") or {}
        for i, (k, v) in enumerate((enc.get("sensors") or {}).items(), 1):
            if i > 99:
                break
            h[f"TEMPE{i:02d}"] = [
                "NaN" if v is None else v,
                f"{labels.get(k, k)} Temperature (C)"[:47],
            ]
    if not inp:
        return _targets(h, r, TARGET_KEYS)

    # -- static: the spectrograph's config, the site ----------------------------------
    h["INSTRUME"] = [_v(cfg.instrument), "Name of the instrument"]
    h["DETECTOR"] = [_v(cfg.detector), "Detector Name"]
    ps = cfg.pixel_size or (None, None)
    h["XPIXSZ"] = [_v(ps[0]), "Pixel Width (microns after binning)"]
    h["YPIXSZ"] = [_v(ps[1]), "Pixel Height (microns after binning)"]
    h["FIBER"] = [_v(cfg.fiber), "Fiber Bundle Used"]
    h["OBSERVER"] = [_v(cfg.observer), "Observer"]
    site = inp.get("site") or {}
    h["SITELAT"] = [_v(site.get("latitude")), "Site latitude (deg N)"]
    h["SITELONG"] = [_v(site.get("longitude")), "East Longitude of the imaging location"]
    h["SITEELEV"] = [_v(site.get("elevation")), "Site Altitude (m)"]
    for kw, comment in PLACEHOLDERS.items():
        h[kw] = [UNKNOWN, comment]

    # -- telescopes ---------------------------------------------------------------------
    snaps: dict[str, dict[str, Any]] = inp.get("telescopes") or {}
    feeding = list(r["telescopes"])
    configured = list(inp.get("configured") or feeding)
    h["TELESCOP"] = [
        "ALL" if len(feeding) > 1 else (feeding[0] if feeding else "NONE"),
        "Telescope name",
    ]
    for kw, key, comment in (
        ("APTDIA", "aperture", "Diameter of the telescope in mm"),
        ("APTAREA", "area", "Collecting area of the telescope in mm^2"),
        ("FOCALLEN", "focal_length", "Focal length of the telescope in mm"),
    ):
        vals = {snaps.get(t, {}).get(key) for t in feeding}
        if len(vals) > 1:
            log.warning("header %s: the feeding telescopes differ (%s): UNKNOWN", kw, vals)
        h[kw] = [vals.pop() if len(vals) == 1 and None not in vals else UNKNOWN, comment]
    sky = inp.get("sky") or {}
    lst = next((snaps[t]["lst"] for t in feeding if "lst" in snaps.get(t, {})), None)
    h["LST"] = [_round(lst, 6) if lst is not None else UNKNOWN, "Local Sidereal Time (hours)"]
    h["SUNALT"] = [_v(sky.get("sun_alt")), "Sun Altitude (deg)"]
    h["MOONRA"] = [_round(_v(sky.get("moon_ra")), 5), "Moon RA (J2000 deg)"]
    h["MOONDEC"] = [_round(_v(sky.get("moon_dec")), 5), "Moon Dec (J2000 deg)"]
    h["MOONILLU"] = [_v(sky.get("moon_illum")), "Moon illuminated fraction"]
    names = r.get("targets") or {}
    mids = r.get("flux_midpoints") or {}
    for tel in configured:
        n = (names.get(tel) or {}).get("n") or inp.get("numbers", {}).get(tel)
        if not n:
            continue
        s = snaps.get(tel, {})
        if tel not in feeding:
            state = FAUSTAT.get(str(s.get("guide_state", "")).lower(), "INACTIVE")
            h[f"FAUSTAT{n}"] = [
                state if state == "FAILED" else "INACTIVE",
                "State of the FAU at start of exposure",
            ]
            continue
        _telescope(h, n, s, r, names.get(tel) or {}, sky, site, mids.get(tel))
    _targets(h, r, TARGET_KEYS)

    # -- read-only sources --------------------------------------------------------------
    for kw, (value, comment) in (inp.get("sources") or {}).items():
        h[kw] = [value, comment]
    return h


def _targets(h: dict[str, list[Any]], r: dict[str, Any], keys: dict[str, Any]) -> dict:
    for tel in r["telescopes"]:
        t = (r.get("targets") or {}).get(tel) or {}
        n = t.get("n")
        if not n:
            continue
        for key, (_, stem, comment) in keys.items():
            h[f"{stem}{n}"] = [_v(t.get(key)), comment.format(n=n)]
    return h


def _telescope(
    h: dict[str, list[Any]],
    n: int,
    s: dict[str, Any],
    r: dict[str, Any],
    target: dict[str, Any],
    sky: dict[str, Any],
    site: dict[str, Any],
    fluxmid: float | None,
) -> None:
    """One feeding telescope's keywords (module doc)."""
    from robofast.fits_writer import airmass

    state = s.get("guide_state")
    h[f"OBJECT{n}"] = [s.get("object") or r["object"], "Object name"]
    h[f"FAUSTAT{n}"] = [
        UNKNOWN if state is None else FAUSTAT.get(str(state).lower(), UNKNOWN),
        "State of the FAU at start of exposure",
    ]
    h[f"XFIBER{n}"] = [_round(_v(s.get("fiber_x")), 4), "X position of fiber on FAU"]
    h[f"YFIBER{n}"] = [_round(_v(s.get("fiber_y")), 4), "Y position of fiber on FAU"]
    # The guide setpoint is the fiber pixel plus this (fiber_offset).
    h[f"XFIBOFF{n}"] = [_round(_v(s.get("fiber_dx")), 4), "Star X offset from fiber (FAU px)"]
    h[f"YFIBOFF{n}"] = [_round(_v(s.get("fiber_dy")), 4), "Star Y offset from fiber (FAU px)"]
    ra, dec = s.get("ra_j2000"), s.get("dec_j2000")
    h[f"TELRA{n}"] = [_round(_v(ra), 7), "Telescope RA (J2000 deg)"]
    h[f"TELDEC{n}"] = [_round(_v(dec), 7), "Telescope Dec (J2000 deg)"]
    # Legacy RAn/DECn: the target's catalogue position (as TARGRAn/TARGDECn).
    h[f"RA{n}"] = [_v(target.get("ra")), "Target RA (J2000 deg), as TARGRA"]
    h[f"DEC{n}"] = [_v(target.get("dec")), "Target Dec (J2000 deg), as TARGDEC"]
    alt = s.get("alt")
    h[f"ALT{n}"] = [_round(_v(alt), 5), "Telescope altitude (deg)"]
    h[f"AZ{n}"] = [_round(_v(s.get("az")), 5), "Telescope azimuth (deg E of N)"]
    am = airmass(float(alt)) if alt is not None else None
    h[f"AIRMASS{n}"] = [_round(_v(am), 5), "Airmass (Kasten & Young 1989)"]
    lst = s.get("lst")
    ha = None
    if lst is not None and target.get("ra") is not None:
        ha = (float(lst) - float(target["ra"]) / 15.0 + 12.0) % 24.0 - 12.0
    h[f"HA{n}"] = [_round(_v(ha), 6), "Target hour angle (hours)"]
    parang = None
    if lst is not None and ra is not None and dec is not None and site.get("latitude") is not None:
        mount_ha = (float(lst) - float(ra) / 15.0 + 12.0) % 24.0 - 12.0
        parang = parallactic_angle(mount_ha, float(dec), float(site["latitude"]))
    h[f"PARANG{n}"] = [_round(_v(parang), 4), "Parallactic Angle (degrees)"]
    moon = None
    if ra is not None and dec is not None and sky.get("moon_ra") is not None:
        moon = _sep(float(ra), float(dec), float(sky["moon_ra"]), float(sky["moon_dec"]))
    h[f"MOONSEP{n}"] = [_round(_v(moon), 4), "Distance between pointing and moon (deg)"]
    h[f"FLUXMID{n}"] = [_v(fluxmid), "Flux-weighted mid exposure time (JD_UTC)"]
    h[f"PMODEL{n}"] = [_v(s.get("pointing_model")), "Pointing Model File"]
    h[f"FOCPOS{n}"] = [_v(s.get("focuser")), "Focus Position (microns)"]
    # The FAU's fiber focus offset from the guider's best focus
    # (fiber_focus_offset, focuser steps at the optics' um_per_step);
    # UNKNOWN without an FAU autofocus (legacy: position minus the port's
    # focus).
    h[f"DEFOCUS{n}"] = [_round(_v(s.get("defocus_mm")), 4), "Intentional defocus (mm)"]
    mech, pos = s.get("rotator_mech"), s.get("rotator_position")
    h[f"ROTMECH{n}"] = [_v(mech), "Mechanical rotator position (degrees)"]
    off = None if mech is None or pos is None else round((pos - mech) % 360.0, 4)
    h[f"ROTOFF{n}"] = [_v(off), "Rotator offset: position - mechanical (deg)"]
    h[f"SKYPA{n}"] = [UNKNOWN, "Position angle on the sky (degrees E of N)"]
    h[f"M3PORT{n}"] = [_v(s.get("port")), "Selected port on the telescope"]
    h[f"OTAFAN{n}"] = [_v(s.get("fans_on")), "OTA Fans on?"]
    h[f"M1TEMP{n}"] = [_v(s.get("m1_temp")), "Primary Mirror Temp (C)"]
    h[f"M2TEMP{n}"] = [_v(s.get("m2_temp")), "Secondary Mirror Temp (C)"]
    h[f"M3TEMP{n}"] = [_v(s.get("m3_temp")), "Tertiary Mirror Temp (C)"]
    h[f"OTAAMB{n}"] = [_v(s.get("ambient_temp")), "OTA Ambient Temp (C)"]
    h[f"OTABCK{n}"] = [_v(s.get("backplate_temp")), "OTA Backplate Temp (C)"]


# -- read-only sources ---------------------------------------------------------------


@dataclass
class PT100Config:
    """The PT100 logs (module doc): ``<dir>/<night>/temp.<C>.<i>.log``, each
    line ``YYYY-MM-DD hh:mm:ss.ffffff,<temp or None>,<sensor label>``,
    the night being ``n`` + the UTC date the line was written (legacy
    ``PT100.py``). Read on this host (a mount) or through ``ssh`` (keys
    only, killed at ``timeout``), as the thermal enclosure's log."""

    dir: str
    ssh: str | None = None
    ssh_command: list[str] = field(default_factory=lambda: ["ssh"])
    connect_timeout: float = 10.0
    timeout: float = 10.0
    controllers: list[str] = field(default_factory=lambda: ["A", "B", "C", "D"])
    channels: int = 4
    #: A line older than this (s) is stale: ``UNKNOWN``.
    stale_after: float = 600.0

    @classmethod
    def from_dict(cls, d: Any) -> PT100Config:
        if not isinstance(d, dict) or not d.get("dir"):
            raise ValueError("header.pt100: {dir, ssh?, ...}")
        d = {k: v for k, v in d.items() if not k.startswith("_")}
        known = {f.name for f in dataclasses.fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"header.pt100: unknown keys {sorted(unknown)}")
        if "ssh_command" in d:
            d["ssh_command"] = [os.path.expandvars(str(x)) for x in d["ssh_command"]]
        cfg = cls(**d)
        if (
            not all(re.fullmatch(r"[A-Z]", c) for c in cfg.controllers)
            or not 1 <= cfg.channels <= 9
        ):
            raise ValueError("header.pt100: controllers single letters, channels 1..9")
        return cfg


#: The sensor of a PT100 line that names it (``Echelle Side``).
_PT100_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?),([^,]*),(.*)$")


def parse_pt100_line(line: str, now: datetime.datetime, stale_after: float) -> tuple[Any, str]:
    """A PT100 log line as (value, label): the temperature, or ``UNKNOWN``
    when it says ``None``, does not parse or is stale."""
    m = _PT100_LINE.match(line.strip())
    if not m:
        return UNKNOWN, ""
    label = m.group(3).strip()
    try:
        when = datetime.datetime.fromisoformat(m.group(1)).replace(tzinfo=datetime.UTC)
        value = float(m.group(2))
    except ValueError:
        return UNKNOWN, label
    if not math.isfinite(value) or (now - when).total_seconds() > stale_after:
        return UNKNOWN, label
    return value, label


class PT100Logs:
    def __init__(self, cfg: PT100Config, now: Callable[[], datetime.datetime]) -> None:
        self.cfg = cfg
        self.now = now

    def sensors(self) -> list[str]:
        return [f"{c}{i}" for c in self.cfg.controllers for i in range(1, self.cfg.channels + 1)]

    def _last_lines(self, night: str) -> dict[str, str | None]:
        c = self.cfg
        names = {s: f"{night}/temp.{s[0]}.{s[1:]}.log" for s in self.sensors()}
        if not c.ssh:
            out: dict[str, str | None] = {}
            for s, rel in names.items():
                p = Path(c.dir) / rel
                try:
                    with p.open("rb") as fh:
                        size = fh.seek(0, os.SEEK_END)
                        fh.seek(max(0, size - 4096))
                        lines = fh.read().decode("utf-8", "replace").splitlines()
                    out[s] = lines[-1] if lines else None
                except FileNotFoundError:
                    out[s] = None
            return out
        # One ssh: each file's last line, prefixed by its sensor (only reads).
        parts = []
        for s, rel in names.items():
            f = shlex.quote(f"{c.dir.rstrip('/')}/{rel}")
            parts.append(f"printf '%s|' {s}; tail -n 1 {f} 2>/dev/null; echo")
        cmd = [
            *c.ssh_command,
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={c.connect_timeout:g}",
            str(c.ssh),
            "; ".join(parts),
        ]
        try:
            p = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=c.timeout
            )
        except subprocess.TimeoutExpired:
            raise OSError(f"ssh timed out after {c.timeout:g} s (killed)") from None
        if p.returncode != 0:
            last = (p.stderr.decode("utf-8", "replace").strip().splitlines() or [""])[-1]
            raise OSError(f"ssh exit {p.returncode}: {last}"[:200])
        got: dict[str, str | None] = dict.fromkeys(names)
        for line in p.stdout.decode("utf-8", "replace").splitlines():
            s, sep, rest = line.partition("|")
            if sep and s in got and rest.strip():
                got[s] = rest
        return got

    def read_sync(self) -> dict[str, tuple[Any, str]]:
        """``{"TEMPA1": (value, comment), ...}``: today's (UTC) files, and for
        any sensor without a line there, yesterday's (just after 00:00 UTC)."""
        now = self.now()
        today = now.astimezone(datetime.UTC).date()
        lines = self._last_lines(f"n{today:%Y%m%d}")
        if any(v is None for v in lines.values()):
            old = self._last_lines(f"n{today - datetime.timedelta(days=1):%Y%m%d}")
            lines = {s: v if v is not None else old.get(s) for s, v in lines.items()}
        out = {}
        for s, line in lines.items():
            value, label = (
                (UNKNOWN, "") if line is None else parse_pt100_line(line, now, self.cfg.stale_after)
            )
            out[f"TEMP{s}"] = (value, f"{label} Temperature (C)".strip())
        return out


class StatusReader:
    """A read-only Alpaca reader: it connects and asks for
    ``Action("Status")``; it has no other request (module doc)."""

    def __init__(self, address: str, device_type: str, timeout: float) -> None:
        from robofast.alpaca_client import AlpacaDevice

        self._dev = AlpacaDevice(address, device_type)
        self.timeout = timeout

    async def status(self) -> Any:
        try:
            await self._dev.connect(timeout=self.timeout)
            text = await self._dev.put(
                "action", timeout=self.timeout, Action="Status", Parameters=""
            )
        finally:
            await self._dev.aclose()
        return json.loads(text) if isinstance(text, str) else text


#: Aqawan PAC STATUS fields -> (legacy keyword stem, kind, comment); the
#: dome's digit is appended (``AQTEMP1``). Shutters and doors give two each.
AQAWAN_KEYS: tuple[tuple[str, str, str, str], ...] = (
    ("SWVersion", "AQSOFTV", "str", "Aqawan software version number"),
    ("EnclHumidity", "INHUMID", "float", "Humidity inside enclosure"),
    ("PanelDoor", "PANELDR", "str", "Aqawan control panel door state"),
    ("Heartbeat", "HRTBEAT", "int", "Heartbeat timer"),
    ("SystemUpTime", "AQPACUP", "str", "PAC uptime (seconds)"),
    ("Fault", "AQFAULT", "str", "Aqawan fault present?"),
    ("Error", "AQERROR", "str", "Aqawan error present?"),
    ("PanelExhaustTemp", "PANLTMP", "float", "Aqawan control panel exhaust temp (C)"),
    ("EnclTemp", "AQTEMP", "float", "Enclosure temperature (C)"),
    ("EnclExhaustTemp", "AQEXTMP", "float", "Enclosure exhaust temperature (C)"),
    ("EnclIntakeTemp", "AQINTMP", "float", "Enclosure intake temperature (C)"),
    ("LightsOn", "AQLITON", "str", "Aqawan lights on?"),
)


def aqawan_keys(digit: str, raw: dict[str, Any] | None) -> dict[str, tuple[Any, str]]:
    """One dome's keywords from its PAC STATUS fields (``raw``; None: the
    read failed, every keyword ``UNKNOWN``)."""
    raw = raw or {}

    def val(field_: str, kind: str) -> Any:
        x = raw.get(field_)
        if x is None:
            return UNKNOWN
        try:
            if kind == "float":
                return float(x)
            if kind == "int":
                return int(float(x))
        except (TypeError, ValueError):
            return UNKNOWN
        return str(x)

    out: dict[str, tuple[Any, str]] = {}
    out[f"AQSOFTV{digit}"] = (val("SWVersion", "str"), "Aqawan software version number")
    for s in (1, 2):
        out[f"AQSHUT{s}{digit}"] = (val(f"Shutter{s}", "str"), f"Aqawan shutter {s} state")
    for field_, stem, kind, comment in AQAWAN_KEYS[1:]:
        out[f"{stem}{digit}"] = (val(field_, kind), comment)
    for d in (1, 2):
        out[f"DOOR{d}{digit}"] = (val(f"EntryDoor{d}", "str"), f"Door {d} into aqawan state")
    return out


class Sources:
    """Reads every configured read-only source once (module doc); never raises."""

    def __init__(self, cfg: HeaderConfig, now: Callable[[], datetime.datetime]) -> None:
        self.cfg = cfg
        self.now = now
        self.weather = cfg.weather_fields()
        self.pt100 = None if cfg.pt100 is None else PT100Logs(PT100Config.from_dict(cfg.pt100), now)

    def configured(self) -> bool:
        c = self.cfg
        return bool(self.weather or c.aqawans or c.pdu or self.pt100)

    async def read(self) -> dict[str, tuple[Any, str]]:
        """``{keyword: (value, comment)}``, bounded by ``source_timeout``
        (whatever has not answered by then is ``UNKNOWN``)."""
        out: dict[str, tuple[Any, str]] = {}
        defaults = self._defaults()
        tasks = [
            asyncio.ensure_future(self._guard(name, coro))
            for name, coro in (
                ("weather", self._weather()),
                ("aqawan", self._aqawans()),
                ("pdu", self._pdus()),
                ("pt100", self._pt100()),
            )
        ]
        done, pending = await asyncio.wait(tasks, timeout=self.cfg.source_timeout)
        for t in pending:
            t.cancel()
        if pending:
            log.warning(
                "header sources: %d not read within %g s: UNKNOWN",
                len(pending),
                self.cfg.source_timeout,
            )
        for t in done:
            out.update(t.result())
        return {**defaults, **out}

    def _defaults(self) -> dict[str, tuple[Any, str]]:
        """Every configured keyword as ``UNKNOWN`` (until read)."""
        out: dict[str, tuple[Any, str]] = {}
        for kw, f in self.weather.items():
            out[kw] = (UNKNOWN, self._weather_comment(kw, f))
        for digit in self.cfg.aqawans:
            out |= aqawan_keys(str(digit), None)
        for kw, spec in self.cfg.pdu.items():
            out[kw] = (UNKNOWN, str(spec.get("comment") or f"{spec['outlet']} powered?"))
        if self.pt100 is not None:
            for s in self.pt100.sensors():
                out[f"TEMP{s}"] = (UNKNOWN, "Temperature (C)")
        return out

    @staticmethod
    async def _guard(name: str, coro: Any) -> dict[str, tuple[Any, str]]:
        try:
            return await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("header source %s failed (%s: %s): UNKNOWN", name, type(exc).__name__, exc)
            return {}

    @staticmethod
    def _weather_comment(kw: str, f: WeatherField) -> str:
        if f.comment:
            return f.comment
        if kw in WEATHER_UNITS:
            return WEATHER_UNITS[kw][1]
        return f"Weather {f.source}.{f.field}" + (f" ({f.unit})" if f.unit else "")

    async def _weather(self) -> dict[str, tuple[Any, str]]:
        if not self.weather:
            return {}
        import httpx

        w = self.cfg.weather or {}
        async with httpx.AsyncClient(timeout=float(w.get("timeout", 5.0)), trust_env=False) as c:
            resp = await c.get(str(w["url"]))
            resp.raise_for_status()
            status = resp.json()
        sources = status.get("sources") or {}
        from robofast.weather_sources import convert

        out: dict[str, tuple[Any, str]] = {}
        for kw, f in self.weather.items():
            comment = self._weather_comment(kw, f)
            src = sources.get(f.source) or {}
            if not src.get("fresh", False):
                log.warning("header %s: weather source %s not fresh: UNKNOWN", kw, f.source)
                out[kw] = (UNKNOWN, comment)
                continue
            if f.field == "@time":
                t = src.get("time")
                out[kw] = (
                    UNKNOWN
                    if not t
                    else datetime.datetime.fromisoformat(t)
                    .astimezone(datetime.UTC)
                    .strftime("%Y-%m-%d %H:%M:%S.%f"),
                    comment,
                )
                continue
            v = (src.get("values") or {}).get(f.field)
            if not isinstance(v, int | float) or isinstance(v, bool) or not math.isfinite(v):
                out[kw] = (UNKNOWN, comment)
                continue
            if kw in WEATHER_UNITS and f.unit is not None:
                v = convert(float(v), f.unit, WEATHER_UNITS[kw][0])
            out[kw] = (round(float(v), 4), comment)
        return out

    async def _aqawans(self) -> dict[str, tuple[Any, str]]:
        out: dict[str, tuple[Any, str]] = {}

        async def one(digit: str, addr: str) -> None:
            try:
                st = await StatusReader(addr, "dome", self.cfg.source_timeout / 2).status()
                raw = st.get("raw") if isinstance(st, dict) else None
            except Exception as exc:
                log.warning("header: Aqawan %s status (%s): UNKNOWN (%s)", digit, addr, exc)
                raw = None
            out.update(aqawan_keys(digit, raw))

        await asyncio.gather(*(one(str(d), a) for d, a in self.cfg.aqawans.items()))
        return out

    async def _pdus(self) -> dict[str, tuple[Any, str]]:
        out: dict[str, tuple[Any, str]] = {}
        by_addr: dict[str, list[str]] = {}
        for kw, spec in self.cfg.pdu.items():
            by_addr.setdefault(str(spec["address"]), []).append(kw)

        async def one(addr: str, kws: list[str]) -> None:
            try:
                st = await StatusReader(addr, "switch", self.cfg.source_timeout / 2).status()
                states = {str(o.get("name")): o.get("on") for o in st if isinstance(o, dict)}
            except Exception as exc:
                log.warning("header: PDU %s status: UNKNOWN (%s)", addr, exc)
                states = {}
            for kw in kws:
                spec = self.cfg.pdu[kw]
                on = states.get(str(spec["outlet"]))
                comment = str(spec.get("comment") or f"{spec['outlet']} powered?")
                out[kw] = (on if isinstance(on, bool) else UNKNOWN, comment)

        await asyncio.gather(*(one(a, k) for a, k in by_addr.items()))
        return out

    async def _pt100(self) -> dict[str, tuple[Any, str]]:
        if self.pt100 is None:
            return {}
        return await asyncio.to_thread(self.pt100.read_sync)


def robofast_version() -> str:
    """robofast's version: ``git describe`` of the checkout, else the
    installed package's."""
    from robofast.registry import software_version

    v = software_version()
    if v != "unknown":
        return v
    try:
        from importlib.metadata import version

        return version("robofast")
    except Exception:
        return "unknown"


def fit_card(value: Any, comment: str) -> list[Any]:
    """``[value, comment]`` with the comment cut to fit one 80-column card
    (``KEYWORD = `` value ``/ `` comment): astropy would otherwise warn
    and cut it itself."""
    if isinstance(value, str):
        width = max(20, len(value) + 2)
    elif isinstance(value, bool):
        width = 20
    else:
        width = max(20, len(repr(value)))
    room = max(0, 80 - 10 - width - 3)
    return [value, comment[:room]]
