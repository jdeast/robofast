"""A real-time hardware rehearsal of the MINERVA RV night (docs/demo.md).

The simulated RV night (:mod:`robofast.testing.rv_night`) with, for
the telescopes chosen on the command line, the **real mount** (its Alpaca
Telescope, Focuser and Rotator) and the **real science camera** in place of
the fakes, **with the enclosure closed**. Everything else is simulated
exactly as in the simulated night: the weather (forced safe), the Aqawan
(the PAC simulator and the real Aqawan Dome server: the *simulated* roof
opens; the real enclosure is never contacted), the supervisor, the guiders
(simulated FAU cameras: they acquire and guide on synthetic star fields
wherever the real mount points), KiwiSpec (simulator and service). The
night's telescopes are exactly the real ones given with ``--telescope``
(any names, e.g. ``t1``, ``t2`` and ``t4``): no simulated telescope is added
for a name that is not given. Opt-in:
``--kiwispec URL`` uses an already-running (real) KiwiSpec service instead
of the simulated one (only ``GET /status`` is checked first, and it must
report ``test_frames``: the service started with ``--test-frames``; never
``/restart_camera`` or ``/backlight``). Every frame, imager and
spectrograph, is a test frame (``IMAGETYP = 'test'``, ``.test`` in the
file name; docs/data.md "Test frames"), and ``--catalog-guide`` makes the
simulated FAU cameras show the real catalog star field around each target
at the real FAU's geometry (docs/demo.md).

* **Real time.** The clock runs at real speed from now, so the real mounts
  point by the real sidereal time. The plan is made now: ``SPECTRUM``
  requests (a B star through iodine, RV standards with iodine, a template
  without; every telescope of the night may feed them) and a few short
  imaging requests per telescope, on stars from
  ``sites/minerva/requests.example.json`` (and the bright stars below, so
  that something is up at any sidereal time) that are within the
  telescopes' altitude limits (21..83 deg) during the rehearsal. It ends
  after ``--duration`` or at morning twilight, whichever is first, or when
  every request is done.
* **A real night** (``--requests``, ``--dispatch``, ``--calibration``;
  docs/demo.md): the real request groups (their own exposure times;
  filters dropped, lamp groups skipped), production's dispatch plan (its
  state, drop box and record replaced by the rehearsal's own), and
  production's calibration plan in the evening (Sun above 0) and the
  morning (Sun above -12), dark frames only -- never a lamp, the slit-flat
  LED or a sequence. The night starts at Sun -6, as production's
  sequencer, and ends at morning twilight (``--duration`` only bounds it);
  the end action, then the morning report (robofast.morning).
* **Azimuth windows** (``--az-window``): the guard refuses slews outside
  the window, and the dispatch scheduler is given it (``min_az``/``max_az``)
  so that it never sends that telescope such a target.
* **No autofocus**: dark frames cannot be focused (a log line says so).
* **Real exposures are dark** (the enclosure is closed). Nothing looks at
  their content (no FWHM, no plate solving); the frames and sidecars are
  written as usual, with the real mount's pointing in the headers.
* **Safety.** It refuses to start without every endpoint of every real
  telescope given explicitly and without ``--i-know-the-enclosure-is-closed``.
  It starts nothing that talks to a real enclosure, PAC or PDU (every
  device server it starts runs without ``--hardware`` on a verified
  simulator: :mod:`robofast.hwgate`); only a ``--recovery`` policy's
  ``powercycle`` rung reaches a real PDU, through a server the operator
  started (below). robofast reaches each real mount
  only through a :class:`~robofast.testing.mount_guard.MountGuard`:
  reads pass, slews outside the altitude limits are refused, robofast's
  ``Park`` becomes "stop tracking, stay where you are" and every other
  command is refused. At the end (also on Ctrl-C or an error) the guard is
  locked and each real mount gets the ``--end-action``: ``leave`` (tracking
  off, where it is; the default) or ``altaz:ALT,AZ`` (tracking off, then a
  slew to that altitude and azimuth).
* **Recovery** (``--recovery NAME=FILE``, per real telescope; the JSON is a
  sequencer ``recovery`` entry, docs/recovery.md, e.g. ``{"telescope":
  {"steps": ["reconnect", "restart", "home"], "restart": {"command":
  [...]}}}``). During the night it is that telescope's ladder in the
  sequencer, exactly as in production: on a device failure the sequencer
  makes the telescope safe and climbs it (the guard forwards what the
  ladder sends a mount: ``Action("Status")``, ``MountConnect``,
  ``MotorsEnable``, ``MotorsDisable``, ``MountDisconnect`` (the
  ``reenable`` rung), ``FindHome``; robofast's PWI server allows
  ``FindHome`` only with ``allow_find_home``). At the preflight, a real
  telescope whose endpoints fail gets its ladder once (bounded by the
  policy's step timeouts; the mount through a guard, so never a real
  ``Park``/``Unpark``) and is read again; if it still fails it is
  **dropped** (a WARNING, and a problem in the evaluation) and the night
  goes on with the others. The rehearsal refuses only when a telescope
  without a recovery policy fails, or when no real telescope is left. A
  policy's ``powercycle`` rung (JDE 2026-11-10) **switches a real outlet**:
  it asks the PDU server named in the policy (``powercycle.pdu``, started
  by the operator with ``--hardware``; the rehearsal starts no PDU
  server) to power-cycle that outlet, under the ladder's guards
  (``requires_parked``: here the guard's park, "stopped where it is";
  the camera idle and, with ``camera_warm_above``, warm; at most
  ``max_powercycles`` a night, ``min_interval`` apart; the PDU server's
  own ``cycle`` outlets and ``min_cycle_interval``). A cycle of the
  mount's own outlet is followed by ``MountConnect``, ``MotorsEnable`` and
  ``FindHome`` through the guard (docs/recovery.md).
* **Cooling** comes from the site's enclosure config, the file production
  runs on (``--site-config``, default ``sites/minerva/aqawan1.json``): each
  real camera's own ``cooling`` entry there (``telescopes.<name>.camera.cooling``;
  docs/cooling.md) keeps it cooled, exactly as in production -- the cooler
  is set when the sequencer starts and whenever it (re)connects the camera
  (every recovery rung), and turned back on if found off. A real camera
  without one has its cooler left alone. There is no command-line setpoint: the config is
  the one place it is set.

``python -m robofast.testing.rehearsal --help``; the tests
(``tests/e2e/test_rehearsal.py``) run it on fake mounts and cameras served
over Alpaca on loopback as if they were real, with a faster clock.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import json
import logging
import math
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from robofast import hwgate, sky
from robofast.config import camera_entry
from robofast.cooling import CoolingConfig
from robofast.dispatch import dispatch_from_config
from robofast.owner import DeviceOwner
from robofast.plan import Idle, Observation
from robofast.plan_record import read_record
from robofast.recovery import MountAccess, RecoveryLadder
from robofast.request_model import Status, load_request_groups
from robofast.sequencer import Sequencer
from robofast.testing.mount_guard import (
    Endpoint,
    MountGuard,
    azimuth,
    lst_hours,
    separation,
)
from robofast.testing.rv_night import (
    MINERVA,
    SEQUENCER,
    SITES,
    NightSettings,
    Outcome,
    SimulatedNight,
    Telescope,
    dispatch_telescopes,
    night_names,
    safety_violations,
)
from robofast.timeline import Timeline

log = logging.getLogger(__name__)

#: robofast's altitude limits for MINERVA (sites/minerva/aqawan1.json).
MIN_ALT, MAX_ALT = 21.0, 83.0
#: Targets are chosen this far inside the limits.
ALT_MARGIN = 2.0
#: In daylight (``ignore_twilight``), no target closer to the Sun than this (deg).
MIN_SUN_SEP = 45.0
#: The dispatch scheduler's azimuth window for a telescope with
#: ``--az-window`` is this far inside the guard's (deg): the guard checks the
#: apparent place at the moment of the slew, the scheduler the J2000 place
#: over the visit.
AZ_MARGIN = 2.0
#: Production's Sun conditions (deg; deploy/robofast-sequencer@.service and
#: robofast-calibrations@.service): evening calibrations only with the Sun
#: above 0, the night's sequencer from -6, morning calibrations only with the
#: Sun above -12 (the dawn exit).
EVENING_CAL_SUN, NIGHT_START_SUN, MORNING_CAL_SUN = 0.0, -6.0, -12.0
#: Request types that are lamp frames: never in a rehearsal.
LAMP_TYPES = ("ARC", "LAMP_FLAT")
#: The spectrograph calibration kinds a rehearsal takes: dark frames only
#: (no lamp, no slit-flat LED).
DARK_KINDS = ("bias", "dark")
#: A calibration plan's keys (robofast.plan.CalibrationPlan).
CALIBRATION_KEYS = {
    "_note",
    "type",
    "biases",
    "darks",
    "spectrograph",
    "spectrograph_telescope",
    "sequences",
}

#: Bright stars added to the example requests' targets so that, at any
#: sidereal time, a B star and a few RV standards are up. Rounded J2000
#: positions (good to about an arcminute): for pointing only, since the
#: spectra are simulated. (name, ra deg, dec deg)
EXTRA_BSTARS = [
    ("HD 358", 2.0965, 29.0904),  # alpha And
    ("HD 23630", 56.8712, 24.1051),  # eta Tau
    ("HD 32630", 76.6288, 41.2345),  # eta Aur
    ("HD 58715", 111.7877, 8.2893),  # beta CMi
    ("HD 160762", 264.8662, 46.0063),  # iota Her
    ("HD 196867", 309.9096, 15.9119),  # alpha Del
    ("HD 214923", 340.3654, 10.8314),  # zeta Peg
    # Low-to-mid declination, spread in RA: a southern azimuth window (e.g.
    # T2's 117-264) has one up at every sidereal time (night 2026-11-21).
    ("HD 886", 3.3090, 15.1836),  # gamma Peg
    ("HD 35468", 81.2828, 6.3497),  # gamma Ori (Bellatrix)
    ("HD 87901", 152.0930, 11.9672),  # alpha Leo (Regulus)
    ("HD 106625", 183.9516, -17.5419),  # gamma Crv
    ("HD 116658", 201.2983, -11.1613),  # alpha Vir (Spica)
    ("HD 155125", 257.5945, -15.7249),  # eta Oph
    ("HD 177724", 286.3525, 13.8635),  # zeta Aql
]
EXTRA_RV = [
    ("HD 3651", 9.8408, 21.2506),
    ("HD 26965", 63.8180, -7.6528),
    ("HD 34411", 79.7854, 40.0992),
    ("HD 50692", 103.8279, 25.3756),
    ("HD 75732", 133.1492, 28.3308),
    ("HD 84737", 147.1475, 46.0211),
    # Low-to-mid declination, spread in RA (see EXTRA_BSTARS).
    ("HD 693", 2.8163, -15.4681),
    ("HD 10700", 26.0170, -15.9375),  # tau Cet
    ("HD 22049", 53.2327, -9.4583),  # eps Eri
    ("HD 38858", 87.1454, -4.0947),
    ("HD 69830", 124.5996, -12.6323),
    ("HD 84117", 145.5600, -23.9156),
    ("HD 102870", 177.6738, 1.7647),  # beta Vir
    ("HD 115617", 199.6013, -18.3111),  # 61 Vir
    ("HD 140538", 236.0076, 2.5153),
    ("HD 146233", 243.9053, -8.3694),  # 18 Sco
    ("HD 164922", 270.6288, 26.3131),
    ("HD 182572", 291.2425, 11.9444),
    ("HD 190406", 301.0258, 17.0703),  # 15 Sge
    ("HD 206860", 326.1304, 14.7719),  # HN Peg
]


@dataclass
class RealTelescope:
    """One real telescope's endpoints (``rotator`` None: it has none)."""

    telescope: Endpoint
    camera: Endpoint
    focuser: Endpoint
    rotator: Endpoint | None


@dataclass
class EndAction:
    """What each real mount does at the end: tracking off and ``leave`` it,
    or slew to ``alt``/``az`` (deg)."""

    kind: str = "leave"
    alt: float | None = None
    az: float | None = None

    @classmethod
    def parse(cls, text: str) -> EndAction:
        if text == "leave":
            return cls()
        m = re.fullmatch(r"altaz:([-+0-9.]+),([-+0-9.]+)", text)
        if not m:
            raise ValueError(f"--end-action {text!r}: expected 'leave' or 'altaz:ALT,AZ'")
        alt, az = float(m[1]), float(m[2])
        if not MIN_ALT <= alt <= MAX_ALT:
            raise ValueError(f"--end-action altitude {alt}: outside {MIN_ALT}..{MAX_ALT}")
        if not 0.0 <= az < 360.0:
            raise ValueError(f"--end-action azimuth {az}: outside 0..360")
        return cls("altaz", alt, az)

    def __str__(self) -> str:
        return "leave" if self.kind == "leave" else f"altaz:{self.alt:g},{self.az:g}"


@dataclass
class RehearsalSettings:
    """The rehearsal (module doc). ``real`` names the real telescopes."""

    real: dict[str, RealTelescope]
    end_action: EndAction = field(default_factory=EndAction)
    #: ``{name: (lo, hi)}``: the mount guard refuses slews outside this
    #: azimuth window (deg) for that real telescope (``--az-window``).
    az_windows: dict[str, tuple[float, float]] = field(default_factory=dict)
    #: Real seconds of the scheduler's clock; the night ends after this or
    #: at morning twilight, whichever first. None (a real night only,
    #: ``real_night``): at morning twilight.
    duration: float | None = 2 * 3600.0
    #: Spectra: exposure time (s; the KiwiSpec simulator's, real seconds).
    exptime: float = 60.0
    #: Imaging requests per telescope (spread over the rehearsal), each
    #: ``image_count`` frames of ``image_exptime`` s.
    images: int = 2
    image_exptime: float = 10.0
    image_count: int = 2
    #: Number of SPECTRUM requests (None: enough for the duration).
    spectra: int | None = None
    #: Observe in daylight (the scheduler's Sun limit off; targets kept
    #: MIN_SUN_SEP from the Sun). Only sensible with the enclosure closed.
    ignore_twilight: bool = False
    console_port: int | None = 0
    #: Seconds the scheduler sleeps when nothing is observable.
    idle_poll: float = 30.0
    #: Test only: the clock's start and speed (default: now, real time).
    start: datetime | None = None
    scale: float = 1.0
    #: The end action's slew bound (s).
    end_slew_timeout: float = 240.0
    #: An already-running KiwiSpec service (``--kiwispec URL``: the REAL
    #: spectrograph) instead of the simulated one: the guiders' flux
    #: reports and the spectra go to it. Never sent ``/restart_camera`` or
    #: ``/backlight`` (the guiders' backlight stays simulated).
    kiwispec_url: str | None = None
    #: ``--catalog-guide``: the simulated FAU guide cameras show the real
    #: catalog star field around each target (robofast.testing.skysim.GuiderSky)
    #: at the FAU's sensor, plate scale and fiber position; this is the
    #: catalog's config (robofast.catalog.catalog_from_config). None: one
    #: synthetic star (the default).
    catalog_guide: dict[str, Any] | None = None
    #: ``--recovery NAME=FILE``: a real telescope's recovery policy (the
    #: sequencer's ``recovery`` entry; module doc).
    recovery: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: ``--site-config``: the enclosure config production runs on (its
    #: cameras' ``cooling``, and the base of the rehearsal's own enclosure
    #: config). None: ``sites/minerva/aqawan1.json``.
    site_config: str | None = None
    #: Real telescopes the preflight dropped: name -> why (set by the
    #: rehearsal; they take no part in the night).
    dropped: dict[str, str] = field(default_factory=dict)
    #: ``--requests`` (or the ``--dispatch`` file's own): the real request
    #: groups, observed instead of the invented ones (:func:`rehearsal_requests`).
    requests: list[dict[str, Any]] | None = None
    #: ``--dispatch``: production's dispatch plan entry (relative paths
    #: resolved), instead of ``sites/minerva/dispatch.example.json``.
    dispatch: dict[str, Any] | None = None
    #: ``--calibration``: production's calibration plan, run before and after
    #: the night (:func:`rehearsal_calibration`).
    calibration: dict[str, Any] | None = None
    #: Where they came from (for the notes).
    sources: dict[str, str] = field(default_factory=dict)

    @property
    def real_night(self) -> bool:
        """A real night (``--requests``/``--dispatch``/``--calibration``):
        evening calibrations, the night from Sun -6 to morning twilight,
        morning calibrations, the morning report (module doc)."""
        return self.requests is not None or self.calibration is not None

    def __post_init__(self) -> None:
        # Any names: the night is the real telescopes given (module doc).
        if not self.real:
            raise ValueError("no real telescope: use robofast.testing.rv_night instead")
        if self.duration is None and (not self.real_night or self.ignore_twilight):
            raise ValueError(
                "--duration is needed (the night ends at morning twilight only for a real night"
                " without --ignore-twilight)"
            )
        for name, policy in self.recovery.items():
            if name not in self.real and name not in self.dropped:
                raise ValueError(f"--recovery {name}: not a real telescope (--telescope)")
            ladder = RecoveryLadder.from_config(name, policy)
            for kind, pol in ladder.policies.items():
                if "powercycle" in pol.steps:
                    log.warning(
                        "--recovery %s: %s may power-cycle PDU switch %s at %s (a real outlet)",
                        name,
                        kind,
                        (pol.powercycle or {}).get("switch"),
                        (pol.powercycle or {}).get("pdu"),
                    )
                if pol.escalation.agent is not None:
                    raise ValueError(
                        f"--recovery {name}: {kind} has an escalate.agent; the rehearsal never"
                        " runs an agent hook (it would act outside the rehearsal's guards)"
                    )
        if self.catalog_guide is not None:
            for name in self.real:
                fau_example(name)  # refuses now, not when its guider starts
        self._warn_unknown_keys()
        for name, entry in self.cooling.items():
            try:
                CoolingConfig.from_dict(entry)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"{self.site_path}: telescopes.{name}.camera.cooling: {exc}"
                ) from exc
        seen: dict[tuple[str, int, int, str], str] = {}
        for name, r in self.real.items():
            for kind, ep in (("telescope", r.telescope), ("camera", r.camera)):
                key = (ep.host, ep.port, ep.number, kind)
                if key in seen:
                    raise ValueError(f"{name} {kind} {ep} is also {seen[key]}'s")
                seen[key] = name

    def _warn_unknown_keys(self) -> None:
        """Warn about keys of the real telescopes' site entries that the
        sequencer cannot interpret (the rehearsal builds its own telescope
        entries, so production's loader never sees these), and about a real
        telescope the site config does not name (its camera's cooler is then
        left alone)."""
        from robofast.sequencer_service import TELESCOPE_KEYS

        tels = self.site()["telescopes"]
        for name in self.real:
            entry = tels.get(name)
            if not isinstance(entry, dict):
                log.warning(
                    "%s: no telescopes.%s: %s's camera cooling is left alone",
                    self.site_path,
                    name,
                    name,
                )
                continue
            unknown = {k for k in entry if not str(k).startswith("_")} - TELESCOPE_KEYS
            if unknown:
                log.warning(
                    "%s: telescopes.%s: ignoring keys it cannot interpret: %s",
                    self.site_path,
                    name,
                    sorted(unknown),
                )

    @property
    def site_path(self) -> Path:
        return Path(self.site_config) if self.site_config else SITES / "aqawan1.json"

    def site(self) -> dict[str, Any]:
        """The site's enclosure config (``site_config``)."""
        try:
            cfg = json.loads(self.site_path.read_text())
        except (OSError, ValueError) as exc:
            raise ValueError(f"--site-config {self.site_path}: {exc}") from exc
        if not isinstance(cfg, dict) or not isinstance(cfg.get("telescopes"), dict):
            raise ValueError(f"--site-config {self.site_path}: no 'telescopes'")
        return cfg

    @property
    def cooling(self) -> dict[str, dict[str, Any]]:
        """Each real camera's ``cooling`` entry in the site config
        (``telescopes.<name>.camera.cooling``; module doc): the only source of
        the rehearsal's setpoints."""
        tels = self.site()["telescopes"]
        out = {}
        for name in self.real:
            if not isinstance(tels.get(name), dict):
                continue
            _, cooling = camera_entry(name, tels[name], str(self.site_path))
            if cooling is not None:
                out[name] = cooling
        return out

    @property
    def active(self) -> list[str]:
        """The telescopes of the night: the real ones given (``--telescope``,
        in that order), less those the preflight dropped."""
        return [n for n in self.real if n not in self.dropped]


class RehearsalRefused(Exception):
    """The rehearsal will not start (the message says why)."""


#: The MINERVA FAU guide camera (ZWO ASI174; sites/minerva/README.md):
#: sensor (nx, ny) pixels. Its plate scale and fiber position come from
#: sites/minerva/guider_tN.example.json (:func:`fau_example`).
FAU_SENSOR = (1936, 1216)
#: ``--catalog-guide``: the simulated pointing error (pixels from the
#: fiber), so the acquisition has to move the target onto the fiber.
FAU_POINTING_OFFSET = (6.0, -4.0)
#: ``--catalog-guide``: a target this close (arcsec) to a catalog star is
#: that star (the extra targets' positions are rounded to about an arcmin).
CATALOG_MATCH_RADIUS = 90.0


def check_kiwispec(url: str, timeout: float = 10.0) -> dict[str, Any]:
    """``GET /status`` of an external KiwiSpec service (refuses if it does
    not answer). Nothing else is sent."""
    try:
        with httpx.Client(trust_env=False, timeout=timeout) as c:
            r = c.get(url.rstrip("/") + "/status")
            r.raise_for_status()
            st = r.json()
    except Exception as exc:
        raise RehearsalRefused(f"--kiwispec {url}: GET /status failed ({exc!r})") from exc
    if not isinstance(st, dict):
        raise RehearsalRefused(f"--kiwispec {url}: /status is not a JSON object: {st!r}")
    if st.get("test_frames") is not True:
        raise RehearsalRefused(
            f"--kiwispec {url}: the service does not write test frames (/status test_frames"
            f" {st.get('test_frames')!r}); a rehearsal's spectra must be marked as tests:"
            ' start it with --test-frames (docs/data.md, "Test frames")'
        )
    return st


def fau_example(name: str) -> dict[str, Any]:
    """The FAU's fiber position and plate scale from
    ``sites/minerva/guider_<name>.example.json``; for a telescope without one
    (T3, T4), from the reference catalog, ``sites/minerva/instruments.json``
    ``telescopes.<name>.fau`` (legacy ``fau_tN.ini``). A ``ValueError`` if
    neither has it."""
    path = SITES / f"guider_{name}.example.json"
    if path.exists():
        g = json.loads(path.read_text())["guide"]
        fiber, scale = g["target"], g["plate_scale"]
    else:
        tels = json.loads((SITES / "instruments.json").read_text())["telescopes"]
        fau = (tels.get(name) or {}).get("fau") or {}
        if fau.get("fiber") is None or fau.get("plate_scale") is None:
            raise ValueError(
                f"--catalog-guide: {name}: no FAU geometry ({path.name} or"
                f" instruments.json telescopes.{name}.fau)"
            )
        fiber, scale = fau["fiber"], fau["plate_scale"]
    return {"fiber": [float(v) for v in fiber], "plate_scale": float(scale)}


def warm_catalog(cfg: dict[str, Any], targets: list[dict[str, Any]], note: Any = print) -> int:
    """Query the catalog around every target (filling its cache, so the
    guiders never wait for a download); refuses with the reason if it
    cannot answer. Returns the number of fields."""
    from robofast.catalog import catalog_from_config

    try:
        cat = catalog_from_config(cfg)
    except Exception as exc:
        raise RehearsalRefused(f"--catalog-guide: no catalog ({exc!r})") from exc
    nx, ny = FAU_SENSOR
    # What a guider asks (GuiderSky: the sensor's far corner from the fiber),
    # with room for the target's match.
    radius = (0.6 * math.hypot(nx, ny) * 0.265 + CATALOG_MATCH_RADIUS + 20.0) / 3600.0
    now = datetime.now(UTC)
    for i, t in enumerate(targets):
        t0 = time.monotonic()
        try:
            s = cat.cone(float(t["ra"]), float(t["dec"]), radius, epoch=now)
        except Exception as exc:
            raise RehearsalRefused(
                f"--catalog-guide: the catalog ({cfg}) cannot answer around {t['name']}"
                f" ({exc!r}); fill its cache (scripts/build_catalog.py) or choose a source that"
                " is reachable (--catalog-source)"
            ) from exc
        note(
            f"catalog field {i + 1}/{len(targets)}: {t['name']}: {len(s)} stars"
            f" ({time.monotonic() - t0:.1f} s)"
        )
    return len(targets)


@dataclass
class RehearsalOutcome(Outcome):
    """:class:`~robofast.testing.rv_night.Outcome` plus the guard's
    records and the end action."""

    rehearsal: RehearsalSettings | None = None
    start_utc: datetime | None = None
    end_utc: datetime | None = None
    why_end: str = ""
    targets: list[dict[str, Any]] = field(default_factory=list)
    slews: list[dict[str, Any]] = field(default_factory=list)
    refused: list[dict[str, Any]] = field(default_factory=list)
    #: name -> what the end action did (and the mount's state after it).
    end: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: name -> what the preflight read.
    preflight: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: The preflight's recovery ladders: one record per telescope tried.
    preflight_recovery: list[dict[str, Any]] = field(default_factory=list)
    #: Recovery commands the guards forwarded to real mounts.
    recovery_commands: list[dict[str, Any]] = field(default_factory=list)
    #: A real night's calibrations: "evening"/"morning" -> what happened
    #: ("done", "skipped: ...", "failed: ...").
    calibrations: dict[str, str] = field(default_factory=dict)
    #: A real night's morning report (robofast.morning), if written.
    report: Path | None = None


# -- the plan ------------------------------------------------------------------------------


def catalog() -> list[dict[str, Any]]:
    """The candidate targets: the example requests' SPECTRUM targets (B stars
    from the ``BSTAR-`` groups) and :data:`EXTRA_BSTARS`, :data:`EXTRA_RV`."""
    raw = json.loads((SITES / "requests.example.json").read_text())
    out: dict[str, dict[str, Any]] = {}
    for g in raw["groups"]:
        bstar = g["id"].startswith("BSTAR-")
        for r in g["requests"]:
            for c in r["configurations"]:
                t = c["target"]
                if c["type"] != "SPECTRUM" or t["name"] in out:
                    continue
                out[t["name"]] = {
                    "name": t["name"],
                    "ra": float(t["ra"]),
                    "dec": float(t["dec"]),
                    "bstar": bstar,
                    **{
                        k: t[k]
                        for k in ("proper_motion_ra", "proper_motion_dec", "epoch", "parallax")
                        if k in t
                    },
                }
    for rows, bstar in ((EXTRA_BSTARS, True), (EXTRA_RV, False)):
        for name, ra, dec in rows:
            out.setdefault(name, {"name": name, "ra": ra, "dec": dec, "bstar": bstar})
    return list(out.values())


def observable(
    targets: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    *,
    ignore_twilight: bool = False,
    step: float = 600.0,
    az_window: tuple[float, float] | None = None,
) -> list[dict[str, Any]]:
    """``targets`` with ``"up"`` (seconds within the limits, with margin, from
    ``start`` to ``end``) and ``"up_now"`` and ``"alt_now"``; those never up
    are left out. Best first: up now, then longest up. With ``az_window``
    ``(lo, hi)`` a target also counts as up only inside that azimuth range.
    ``"windows"`` lists the ``(start, end)`` spans it is up (trimmed at the
    end, so a slew commanded inside one stays inside)."""
    from astropy import units as u
    from astropy.coordinates import AltAz, SkyCoord, get_body
    from astropy.time import Time

    n = max(2, math.ceil((end - start).total_seconds() / step) + 1)
    times = [start + (end - start) * i / (n - 1) for i in range(n)]
    ra = [t["ra"] / 15.0 for t in targets]
    dec = [t["dec"] for t in targets]
    alt = sky.altitudes(MINERVA, ra, dec, [times] * len(targets))
    ok = (alt >= MIN_ALT + ALT_MARGIN) & (alt <= MAX_ALT - ALT_MARGIN)
    if ignore_twilight:
        tt = Time(times)
        sun = get_body("sun", tt, MINERVA.location).transform_to(
            AltAz(obstime=tt, location=MINERVA.location)
        )
        coords = SkyCoord(
            ra=np.asarray(ra)[:, None] * 15 * u.deg, dec=np.asarray(dec)[:, None] * u.deg
        )
        frame = AltAz(obstime=tt, location=MINERVA.location)
        sep = coords.transform_to(frame).separation(sun).deg
        ok &= sep >= MIN_SUN_SEP
    if az_window is not None:
        lsts = [lst_hours(tm, MINERVA.longitude) for tm in times]
        for i, (r_h, d) in enumerate(zip(ra, dec, strict=True)):
            for k, lst in enumerate(lsts):
                az = azimuth(r_h, d, lst, MINERVA.latitude)
                ok[i, k] &= az_window[0] <= az <= az_window[1]
    dt = (end - start).total_seconds() / (n - 1)
    out = []
    for t, row, a in zip(targets, ok, alt, strict=True):
        if row.any():
            entry = {
                **t,
                "up": float(row.sum() * dt),
                "up_now": bool(row[0]),
                "alt_now": float(a[0]),
            }
            spans, k = [], 0
            while k < n:
                if row[k]:
                    j = k
                    while j + 1 < n and row[j + 1]:
                        j += 1
                    lo, hi = times[k], times[j]
                    if j < n - 1:  # it leaves after times[j]: stop starting well before
                        hi -= timedelta(seconds=min(300.0, step / 2))
                    spans.append((lo, hi))
                    k = j + 1
                else:
                    k += 1
            entry["windows"] = [(a0, b0) for a0, b0 in spans if b0 > a0]
            if not entry["windows"]:
                continue
            out.append(entry)
    out.sort(key=lambda t: (not t["up_now"], -t["up"]))
    return out


def _az_intersection(s: RehearsalSettings) -> tuple[float, float] | None:
    """The azimuth range every ``--az-window`` allows (None: no window). A
    simulated telescope observes the same plan, so it is restricted too."""
    if not s.az_windows:
        return None
    lo = max(w[0] for w in s.az_windows.values())
    hi = min(w[1] for w in s.az_windows.values())
    if lo >= hi:
        raise RehearsalRefused(f"the --az-window ranges do not overlap ({s.az_windows})")
    return lo, hi


def morning_twilight(start: datetime, limit: float = -12.0) -> datetime:
    """The first time after ``start`` with the Sun above ``limit`` and rising
    (to a minute)."""
    t = start
    for _ in range(24 * 60 // 10):
        s = sky.sky_now(MINERVA, t)
        if s.sun_alt > limit and s.sun_rising:
            break
        t += timedelta(minutes=10)
    while t > start:
        s = sky.sky_now(MINERVA, t - timedelta(minutes=1))
        if not (s.sun_alt > limit and s.sun_rising):
            break
        t -= timedelta(minutes=1)
    return t


#: How long a rehearsal spectrum request stays open after its slot starts
#: (scheduler time): long enough that a scheduler running behind still finds
#: it, short enough that it cannot be spent hours early.
REQUEST_HOLD = timedelta(minutes=20)


def allot(
    rv: list[dict[str, Any]],
    bstars: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    n: int,
) -> tuple[list[tuple[datetime, datetime, dict[str, Any], bool]], list[tuple[datetime, datetime]]]:
    """The ``n`` spectrum slots from ``start`` to ``end``, each given a target
    observable at its middle (``observable``'s ``"windows"``): ``(slot start,
    slot end, target, is a B star)``; and the spans no target covers.

    Requests are allotted over time, not over targets (night 2026-11-21:
    handed out cyclically, ~50 per RV target, the targets up early spent
    theirs by 06:41 UTC and the night idled with the roof closed). Among the
    targets up in a slot the one with the fewest requests per hour of its
    windows so far is taken, so each target's count follows its window
    length. The first slot takes a B star when one is up."""

    def length(t: dict[str, Any]) -> float:
        return sum((b - a).total_seconds() for a, b in t["windows"]) or 1.0

    def up(t: dict[str, Any], when: datetime) -> bool:
        return any(a <= when <= b for a, b in t["windows"])

    used: dict[str, int] = {}
    slots: list[tuple[datetime, datetime, dict[str, Any], bool]] = []
    gaps: list[tuple[datetime, datetime]] = []
    width = (end - start) / n
    for k in range(n):
        t0, t1 = start + width * k, start + width * (k + 1)
        mid = t0 + width / 2
        pool = [t for t in bstars if up(t, mid)] if k == 0 else []
        is_b = bool(pool)
        pool = pool or [t for t in rv if up(t, mid)] or [t for t in bstars if up(t, mid)]
        if not pool:
            if gaps and gaps[-1][1] == t0:
                gaps[-1] = (gaps[-1][0], t1)
            else:
                gaps.append((t0, t1))
            continue
        t = min(pool, key=lambda x: (used.get(x["name"], 0) / length(x), -length(x), x["name"]))
        used[t["name"]] = used.get(t["name"], 0) + 1
        slots.append((t0, t1, t, is_b or t.get("bstar", False)))
    return slots, gaps


def make_requests(
    s: RehearsalSettings,
    start: datetime,
    end: datetime,
    targets: list[dict[str, Any]],
    note: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """The rehearsal's request groups (module doc) from ``observable``'s
    targets. The default (whole-night) count of spectra is allotted over time
    (:func:`allot`), and any span with nothing observable is reported
    (``note``, else a warning) before the night starts; an explicit
    ``spectra`` count takes the targets best first, each request open across
    all of its target's windows."""
    if not targets:
        raise RehearsalRefused(
            f"nothing in the catalog is within {MIN_ALT + ALT_MARGIN}..{MAX_ALT - ALT_MARGIN} deg"
            f" between {start:%H:%M} and {end:%H:%M} UTC"
        )
    bstars = [t for t in targets if t["bstar"]]
    rv = [t for t in targets if not t["bstar"]] or targets
    real_seconds = (end - start).total_seconds() / s.scale
    n = s.spectra
    if n is None:
        n = max(3, math.ceil(real_seconds / (s.exptime + 60.0)) + 2)
    window = {"start": start.isoformat(), "end": end.isoformat()}

    def windows(t: dict[str, Any]) -> list[dict[str, str]]:
        if "windows" not in t:
            return [window]
        return [{"start": a.isoformat(), "end": b.isoformat()} for a, b in t["windows"]]

    def target(t: dict[str, Any]) -> dict[str, Any]:
        keep = ("proper_motion_ra", "proper_motion_dec", "epoch", "parallax")
        return {
            "type": "ICRS",
            "name": t["name"],
            "ra": t["ra"],
            "dec": t["dec"],
            **{k: t[k] for k in keep if k in t},
        }

    groups = []
    if s.spectra is None:
        # The whole night (the default count): allotted over time (allot).
        slots, gaps = allot(rv, bstars, start, end, n)
    else:
        # An explicit, usually short list (a test, a demo): the targets best
        # first (up now, then longest up), each request open across all of
        # its target's windows, so the list is done as soon as it can be
        # (PR #156: slotting 3 spectra over a 9 h fast-clock night left the
        # later ones closed for most of the test).
        slots, gaps, j = [], [], 0
        for k in range(n):
            if k == 0 and bstars:
                t, is_b = bstars[0], True
            else:
                t, is_b = rv[j % len(rv)], False
                j += 1
            slots.append((start, end, t, is_b))
    if gaps:
        spans = ", ".join(f"{a:%H:%M}-{b:%H:%M}" for a, b in gaps)
        msg = (
            f"no rehearsal target is observable (altitude limits"
            f"{', the azimuth window' if _az_intersection(s) else ''}) during {spans} UTC:"
            " the night idles then, with the enclosure closed"
        )
        (note or log.warning)(msg)
    for k, (t0, _t1, t, is_b) in enumerate(slots):
        if k == 0 and is_b:
            role, iodine = "B star through iodine", True
        elif k == 2:
            role, iodine = "template (iodine out)", False
        else:
            role, iodine = "RV standard", True
        hold_end = min(end, t0 + REQUEST_HOLD) if s.spectra is None else end
        spans_k = [
            {"start": max(a, t0).isoformat(), "end": min(b, hold_end).isoformat()}
            for a, b in t["windows"]
            if a < hold_end and b > t0
        ]
        gid = f"REH{k + 1:02d}"
        ic = {
            "exposure_time": s.exptime,
            "exposure_count": 1,
            "extra_params": {"iodine": iodine},
        }
        groups.append(
            {
                "id": gid,
                "name": f"{role}: {t['name']}",
                "proposal": "rehearsal",
                "ipp_value": max(1.0, 10.0 - 0.1 * k),
                "requests": [
                    {
                        "id": f"{gid}-r",
                        "extra_params": {"telescopes": s.active},
                        "windows": spans_k,
                        "configurations": [
                            {
                                "id": f"{gid}-spec",
                                "type": "SPECTRUM",
                                "instrument_type": "spectrograph",
                                "target": target(t),
                                "instrument_configs": [ic],
                            }
                        ],
                    }
                ],
            }
        )
    # Imaging: spread over the rehearsal, per telescope, on the highest
    # target up in the middle of each window.
    span = end - start
    for name in s.active:
        for i in range(s.images):
            w0, w1 = start + span * i / s.images, start + span * (i + 1) / s.images
            mid = w0 + (w1 - w0) / 2
            best = observable(
                targets,
                mid,
                mid + timedelta(minutes=1),
                ignore_twilight=s.ignore_twilight,
                az_window=_az_intersection(s),
            )
            if not best:
                continue
            t = max(best, key=lambda x: x["alt_now"])
            spans = [{"start": w0.isoformat(), "end": w1.isoformat()}]
            if _az_intersection(s) is not None:  # only while it is inside the window
                inside = observable(
                    [t], w0, w1, ignore_twilight=s.ignore_twilight, az_window=_az_intersection(s)
                )
                if not inside:
                    continue
                spans = windows(inside[0])
            gid = f"IMG-{name}-{i + 1}"
            groups.append(
                {
                    "id": gid,
                    "name": f"imaging on {name}: {t['name']}",
                    "proposal": "rehearsal",
                    "ipp_value": 20,
                    "requests": [
                        {
                            "id": f"{gid}-r",
                            "location": {"telescope": name},
                            "windows": spans,
                            "configurations": [
                                {
                                    "id": f"{gid}-img",
                                    "type": "EXPOSE",
                                    "instrument_type": "imager",
                                    "target": target(t),
                                    "instrument_configs": [
                                        {
                                            "exposure_time": s.image_exptime,
                                            "exposure_count": s.image_count,
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                }
            )
    return groups


# -- a real night's requests, dispatch plan and calibrations ------------------------------


def _read_json(path: str | Path, what: str) -> Any:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise RehearsalRefused(f"{what} {path}: {exc}") from exc


def load_requests(path: str | Path, what: str = "--requests") -> list[dict[str, Any]]:
    """The request groups of a request file (``{"groups": [...]}`` as
    ``sites/minerva/requests.example.json`` and ``target_sheet export``
    write it, or a bare list), checked by the request model."""
    raw = _read_json(path, what)
    groups = raw.get("groups") if isinstance(raw, dict) else raw
    if not isinstance(groups, list):
        raise RehearsalRefused(f"{what} {path}: expected {{'groups': [...]}} or a list of groups")
    try:
        load_request_groups(json.loads(json.dumps(groups)))
    except ValueError as exc:
        raise RehearsalRefused(f"{what} {path}: {exc}") from exc
    return groups


def rehearsal_requests(
    groups: list[dict[str, Any]], telescopes: list[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Real request groups as the rehearsal observes them, and a note for
    each change: a group with lamp frames (``ARC``, ``LAMP_FLAT``) is left
    out (the rehearsal never fires a lamp); a filter is dropped (the
    rehearsal's cameras have no filter wheel: the frames are taken
    unfiltered, with the request's own exposure times); a request only for
    telescopes not in the night is noted (it is never scheduled)."""
    out, notes = [], []
    for g in json.loads(json.dumps(groups)):
        reqs = g.get("requests") or []
        types = {c.get("type") for r in reqs for c in r.get("configurations") or []}
        lamps = sorted(t for t in types if t in LAMP_TYPES)
        if lamps:
            notes.append(
                f"request group {g.get('id')}: skipped: {', '.join(lamps)} (lamp frames; a"
                " rehearsal never fires a lamp)"
            )
            continue
        for r in reqs:
            dropped = []
            for c in r.get("configurations") or []:
                for ic in c.get("instrument_configs") or []:
                    oe = ic.get("optical_elements")
                    if isinstance(oe, dict) and "filter" in oe:
                        dropped.append(str(oe.pop("filter")))
                        if not oe:
                            del ic["optical_elements"]
            if dropped:
                notes.append(
                    f"request {r.get('id')}: filter {', '.join(dict.fromkeys(dropped))} dropped:"
                    " the rehearsal's cameras have no filter wheel (taken unfiltered, same"
                    " exposure times)"
                )
            loc = (r.get("location") or {}).get("telescope")
            want = [loc] if loc else (r.get("extra_params") or {}).get("telescopes")
            if want and not set(want) & set(telescopes):
                notes.append(
                    f"request {r.get('id')}: only for {', '.join(want)}, not in tonight's"
                    f" rehearsal ({', '.join(telescopes)}): never scheduled"
                )
        out.append(g)
    return out, notes


def request_targets(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The fixed (ICRS) targets of request groups, once each (``catalog``'s
    shape: name, ra, dec, proper motion)."""
    out: dict[str, dict[str, Any]] = {}
    keep = ("proper_motion_ra", "proper_motion_dec", "epoch", "parallax")
    for g in groups:
        for r in g.get("requests") or []:
            for c in r.get("configurations") or []:
                t = c.get("target") or {}
                if t.get("type", "ICRS") != "ICRS" or t.get("ra") is None or t.get("dec") is None:
                    continue
                name = str(t.get("name") or f"{t['ra']},{t['dec']}")
                out.setdefault(
                    name,
                    {
                        "name": name,
                        "ra": float(t["ra"]),
                        "dec": float(t["dec"]),
                        "bstar": False,
                        **{k: t[k] for k in keep if k in t},
                    },
                )
    return list(out.values())


def longest_exposure(groups: list[dict[str, Any]]) -> float:
    """The longest single configuration of the groups (s: exposure time
    times count, summed over its instrument configs)."""
    best = 0.0
    for g in groups:
        for r in g.get("requests") or []:
            for c in r.get("configurations") or []:
                best = max(
                    best,
                    sum(
                        float(ic.get("exposure_time") or 0) * int(ic.get("exposure_count") or 1)
                        for ic in c.get("instrument_configs") or []
                    ),
                )
    return best


def load_dispatch(path: str | Path) -> dict[str, Any]:
    """A dispatch plan entry (production's, e.g. ``/etc/robofast/dispatch.json``),
    its relative ``requests`` and ``vetting`` resolved against its directory.
    The rehearsal replaces its state, ToO drop box and plan record with its
    own (never production's files)."""
    entry = _read_json(path, "--dispatch")
    if not isinstance(entry, dict) or entry.get("type", "dispatch") != "dispatch":
        raise RehearsalRefused(f"--dispatch {path}: not a dispatch plan entry")
    if not isinstance(entry.get("telescopes"), dict) or not entry["telescopes"]:
        raise RehearsalRefused(f"--dispatch {path}: no 'telescopes'")
    entry = json.loads(json.dumps(entry))
    entry.pop("_note", None)
    base = Path(path).resolve().parent
    for key in ("requests", "vetting"):
        if isinstance(entry.get(key), str) and not Path(entry[key]).is_absolute():
            entry[key] = str(base / entry[key])
    return entry


def load_calibration(path: str | Path) -> dict[str, Any]:
    """A calibration plan (``sites/minerva/calibration.example.json``;
    production's ``/etc/robofast/aqawan1-calibration.json``)."""
    entry = _read_json(path, "--calibration")
    if not isinstance(entry, dict) or entry.get("type") != "calibration":
        raise RehearsalRefused(f"--calibration {path}: not a calibration plan (type calibration)")
    unknown = set(entry) - CALIBRATION_KEYS
    if unknown:
        raise RehearsalRefused(f"--calibration {path}: unknown keys {sorted(unknown)}")
    return entry


def rehearsal_calibration(
    raw: dict[str, Any], telescopes: list[str]
) -> tuple[dict[str, Any], list[str]]:
    """A calibration plan as the rehearsal runs it, and a note for each
    change: only dark frames -- the cameras' biases and darks, the
    spectrograph's ``bias`` and ``dark`` frames. A lamp frame (``thar``,
    ``fiberflat``), a slit flat (the slit-flat LED) and the config-defined
    ``sequences`` (they may switch lamps) are skipped: a rehearsal never fires
    a lamp or touches the LED or the backlight."""
    entry = json.loads(json.dumps(raw))
    entry.pop("_note", None)
    notes = []
    spec = []
    for f in entry.get("spectrograph") or []:
        kind = f.get("kind") if isinstance(f, dict) else None
        if kind in DARK_KINDS:
            spec.append(f)
            continue
        why = {
            "thar": "a lamp frame",
            "fiberflat": "a lamp frame",
            "slitflat": "the slit-flat LED",
        }.get(str(kind), "not a dark frame")
        notes.append(
            f"calibration: spectrograph {kind} frames skipped ({why}: a rehearsal takes only"
            " biases and darks, never a lamp or the LED)"
        )
    entry["spectrograph"] = spec
    if entry.pop("sequences", None):
        notes.append(
            "calibration: sequences skipped (a sequence may switch a lamp: a rehearsal takes"
            " only biases and darks)"
        )
    st = entry.get("spectrograph_telescope")
    if st is not None and st not in telescopes:
        entry.pop("spectrograph_telescope")
        notes.append(
            f"calibration: spectrograph_telescope {st} is not in tonight's rehearsal; the"
            f" spectrograph's calibrations go through {telescopes[0] if telescopes else '-'}"
        )
    return entry, notes


def calibration_seconds(entry: dict[str, Any]) -> float:
    """A bound on a calibration plan's run (s): every frame's exposure plus
    a minute's readout and download each, plus a quarter of an hour."""
    total = 60.0 * int(entry.get("biases") or 0)
    for exptime, count in entry.get("darks") or []:
        total += (float(exptime) + 60.0) * int(count)
    for f in entry.get("spectrograph") or []:
        total += (float(f.get("exptime") or 0) + 60.0) * int(f.get("n") or 1)
    return total + 900.0


def sun_crossing(start: datetime, limit: float) -> datetime:
    """The first time from ``start`` with the Sun below ``limit`` (to a
    minute; ``start`` if it already is)."""
    t = start
    for _ in range(24 * 60 // 10):
        if sky.sky_now(MINERVA, t).sun_alt < limit:
            break
        t += timedelta(minutes=10)
    while t > start and sky.sky_now(MINERVA, t - timedelta(minutes=1)).sun_alt < limit:
        t -= timedelta(minutes=1)
    return t


class RehearsalEnd:
    """A plan wrapper: the night is over (``None``) at ``end`` or, with
    ``when_done``, once every request is done (a real night, as production,
    goes on until its end). A telescope reserved for another's spectrum
    still gets it (the leader would wait for it otherwise)."""

    def __init__(
        self, inner: Any, dispatch: Any, end: datetime, clock: Any, when_done: bool = True
    ) -> None:
        self.inner, self.dispatch, self.end, self.clock = inner, dispatch, end, clock
        self.when_done = when_done
        self.why: str = ""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") or name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)

    def _over(self) -> str | None:
        if self.clock() >= self.end:
            return f"the rehearsal's end ({self.end:%H:%M:%S} UTC)"
        configs = [c for g in self.dispatch.groups.values() for c in g.configurations()]
        if self.when_done and configs and all(Status(c.status).terminal for c in configs):
            return "every request done"
        return None

    def _member(self, telescope: str, obs: Any) -> bool:
        return (
            isinstance(obs, Observation)
            and obs.spectrum is not None
            and obs.spectrum.get("leader") not in (None, telescope)
        )

    async def next_observation(self, telescope: str) -> Observation | Idle | None:
        why = self._over()
        if why is None:
            return await self.inner.next_observation(telescope)
        if self._member(telescope, await self.inner.peek(telescope)):
            return await self.inner.next_observation(telescope)
        if not self.why:
            self.why = why
            log.warning("rehearsal over: %s", why)
        return None

    async def peek(self, telescope: str) -> Observation | Idle | None:
        if self._over() is None:
            return await self.inner.peek(telescope)
        nxt = await self.inner.peek(telescope)
        return nxt if self._member(telescope, nxt) else None

    def report(self, *args: Any, **kw: Any) -> None:
        self.inner.report(*args, **kw)


# -- the rehearsal --------------------------------------------------------------------------


def _alpaca_get(client: httpx.Client, url: str) -> Any:
    r = client.get(url, params={"ClientID": 1, "ClientTransactionID": 0})
    r.raise_for_status()
    d = r.json()
    if d.get("ErrorNumber"):
        raise RuntimeError(f"{d.get('ErrorNumber')}: {d.get('ErrorMessage')}")
    return d.get("Value")


def _alpaca_put(client: httpx.Client, url: str, **values: Any) -> None:
    form = {"ClientID": "1", "ClientTransactionID": "0", **{k: str(v) for k, v in values.items()}}
    r = client.put(url, data=form)
    r.raise_for_status()
    d = r.json()
    if d.get("ErrorNumber"):
        raise RuntimeError(f"{d.get('ErrorNumber')}: {d.get('ErrorMessage')}")


def preflight(s: RehearsalSettings, timeout: float = 10.0) -> dict[str, dict[str, Any]]:
    """Read every real endpoint once; :class:`RehearsalRefused` with every
    problem found. Nothing moves: the only command is ``Connected=True`` to
    a device not yet connected (as robofast's device owners do anyway). A
    focuser or rotator that does not answer is only noted (they are read for
    the FITS headers)."""
    seen, problems = preflight_problems(s, timeout=timeout)
    if problems:
        raise RehearsalRefused("; ".join(t for p in problems.values() for _, t in p))
    return seen


def preflight_problems(
    s: RehearsalSettings, names: list[str] | None = None, timeout: float = 10.0
) -> tuple[dict[str, dict[str, Any]], dict[str, list[tuple[str, str]]]]:
    """:func:`preflight` without refusing: what it read, and per telescope
    its problems as ``(device kind, text)`` (only telescopes with problems).
    ``names``: only these real telescopes."""
    problems: dict[str, list[tuple[str, str]]] = {}
    seen: dict[str, dict[str, Any]] = {}
    with httpx.Client(trust_env=False, timeout=timeout) as c:
        for name, r in s.real.items():
            if names is not None and name not in names:
                continue
            bad: list[tuple[str, str]] = []
            info: dict[str, Any] = {}
            seen[name] = info
            for kind, ep in (
                ("telescope", r.telescope),
                ("focuser", r.focuser),
                ("rotator", r.rotator),
                ("camera", r.camera),
            ):
                if ep is None:
                    continue
                url = ep.url(kind)
                sim = _loopback(ep.host) and hwgate.is_simulator(ep.host, ep.port)
                info[f"{kind}_endpoint"] = str(ep)
                info[f"{kind}_simulator"] = sim
                what = "a verified robofast simulator" if sim else "NOT a verified simulator: REAL"
                log.warning("%s %s at %s: %s", name, kind, ep, what)
                try:
                    if kind != "camera" and not _alpaca_get(c, url + "/connected"):
                        # A robofast device server keeps Connected per Alpaca
                        # client; connecting is what its clients do anyway.
                        log.warning("%s %s at %s: connecting it", name, kind, ep)
                        _alpaca_put(c, url + "/connected", Connected=True)
                    if kind == "telescope":
                        if not _alpaca_get(c, url + "/connected"):
                            bad.append((kind, f"{name} telescope at {ep}: not connected"))
                        if _alpaca_get(c, url + "/atpark"):
                            bad.append(
                                (
                                    kind,
                                    f"{name} telescope at {ep} is parked: unpark it yourself"
                                    " first (the rehearsal never sends a real mount Park or"
                                    " Unpark)",
                                )
                            )
                        for m in ("rightascension", "declination", "altitude", "azimuth"):
                            info[m] = _alpaca_get(c, f"{url}/{m}")
                        info["tracking"] = _alpaca_get(c, url + "/tracking")
                        if s.end_action.kind == "altaz" and not _alpaca_get(
                            c, url + "/canslewaltazasync"
                        ):
                            bad.append((kind, f"{name} telescope at {ep} cannot SlewToAltAzAsync"))
                    elif kind == "camera":
                        if not _alpaca_get(c, url + "/connected"):
                            log.warning("%s camera at %s: connecting it", name, ep)
                            _alpaca_put(c, url + "/connected", Connected=True)
                        state = _alpaca_get(c, url + "/camerastate")
                        info["camera_state"] = state
                        if state != 0:
                            why = f"{name} camera at {ep}: CameraState {state}, not idle"
                            bad.append((kind, why))
                        for m in ("cameraxsize", "cameraysize"):
                            info[m] = _alpaca_get(c, f"{url}/{m}")
                    else:
                        info[f"{kind}_position"] = _alpaca_get(c, url + "/position")
                except Exception as exc:
                    if kind in ("focuser", "rotator"):
                        info[f"{kind}_error"] = repr(exc)
                        log.warning("%s %s at %s: %r (headers will lack it)", name, kind, ep, exc)
                    else:
                        bad.append((kind, f"{name} {kind} at {ep}: {exc!r}"))
            if bad:
                problems[name] = bad
    return seen, problems


def _loopback(host: str) -> bool:
    try:
        return all(a.is_loopback for a in hwgate.resolve(host, what="endpoint"))
    except hwgate.HardwareNotAllowed:
        return False


class Rehearsal(SimulatedNight):
    """The rehearsal's services and night (module doc)."""

    #: A rehearsal is never a science night: every frame is a test frame.
    TEST_FRAMES = True

    def __init__(self, out: Path, settings: RehearsalSettings) -> None:
        # Its own copy: the preflight may drop real telescopes.
        settings = dataclasses.replace(
            settings,
            real=dict(settings.real),
            az_windows=dict(settings.az_windows),
            dropped=dict(settings.dropped),
        )
        self.r = settings
        start = settings.start or datetime.now(UTC)
        base = NightSettings(
            telescopes=tuple(settings.active),
            scale=settings.scale,
            start=start,
            rv_exptime=settings.exptime,
            console_port=settings.console_port,
        )
        super().__init__(out, base)
        self.outcome = RehearsalOutcome(
            self.out, base, reopen_hold=base.reopen_hold, rehearsal=settings
        )
        self.set_clock(start, settings.scale)
        self.guard: MountGuard | None = None
        self._ended = False

    # -- the services ----------------------------------------------------------------

    async def start(self) -> None:
        r = self.r
        self.outcome.t_start = time.monotonic()
        if r.kiwispec_url:
            st = await asyncio.to_thread(check_kiwispec, r.kiwispec_url)
            self._note(
                f"KiwiSpec: EXTERNAL service at {r.kiwispec_url} -- the REAL spectrograph takes"
                f" the spectra (state {st.get('state')!r}); no simulated KiwiSpec is started"
            )
        if r.catalog_guide is not None:
            start = self.clock()
            if r.requests is not None:
                # Only those up during the night (a request file lists the
                # whole season): fewer catalog fields to fetch.
                targets = observable(
                    request_targets(rehearsal_requests(r.requests, r.active)[0]),
                    start,
                    self._night_end(start),
                    ignore_twilight=r.ignore_twilight,
                )
            else:
                targets = observable(
                    catalog(),
                    start,
                    self._night_end(start),
                    ignore_twilight=r.ignore_twilight,
                    az_window=_az_intersection(r),
                )
            self._note(
                f"--catalog-guide: catalog {r.catalog_guide}; checking {len(targets)} fields"
            )
            await asyncio.to_thread(warm_catalog, r.catalog_guide, targets, self._note)
        self.outcome.preflight = await self._preflight()
        await super().start()

    async def _preflight(self) -> dict[str, dict[str, Any]]:
        """:func:`preflight`, with each failing telescope's recovery ladder
        once (module doc): refuses if a telescope without one fails or no
        real telescope is left; drops a telescope that still fails."""
        r = self.r
        seen, problems = await asyncio.to_thread(preflight_problems, r)
        if any(name not in r.recovery for name in problems):
            raise RehearsalRefused("; ".join(t for p in problems.values() for _, t in p))
        for name in sorted(problems):
            texts = "; ".join(t for _, t in problems[name])
            log.warning("%s: preflight failed (%s): its recovery ladder, once", name, texts)
            self._note(f"WARNING: {name}: preflight failed ({texts}); trying its recovery ladder")
            await self._recover_preflight(name, sorted({k for k, _ in problems[name]}))
            again, still = await asyncio.to_thread(preflight_problems, r, [name])
            seen.update(again)
            # The ladder's own verdict counts too: its devices may answer
            # again (a restarted PWI server) while the mount behind them is
            # still unusable (MINERVA T3/T4 2026-11-26: PWI2 back, its mount
            # controller down; admitted, then dropped at the first command).
            failed = [
                x
                for x in self.outcome.preflight_recovery
                if x["telescope"] == name and not x["recovered"]
            ]
            if not still.get(name) and not failed:
                self._note(f"{name}: recovered at the preflight; it takes part in the night")
                continue
            why = "; ".join(t for _, t in still.get(name, ())) or "; ".join(
                f"its {x['device']} ladder did not recover it ({', '.join(x['tried'])})"
                for x in failed
            )
            r.dropped[name] = why
            del r.real[name]
            r.az_windows.pop(name, None)
            self.s.telescopes = tuple(r.active)
            seen[name]["dropped"] = why
            log.warning("%s DROPPED from the rehearsal: %s", name, why)
            self._note(
                f"WARNING: {name} DROPPED: still failing after its recovery ladder ({why});"
                f" the night goes on with {', '.join(r.active) or 'nothing'}"
            )
        if not r.real:
            raise RehearsalRefused(
                "no real telescope left: "
                + "; ".join(f"{n} dropped ({w})" for n, w in sorted(r.dropped.items()))
            )
        return seen

    async def _recover_preflight(self, name: str, kinds: list[str]) -> None:
        """``name``'s recovery ladder for each failing device it has a policy
        for (the mount through a guard of its own: never a real Park)."""
        from robofast.alpaca_client import AlpacaDevice

        o = self.outcome
        assert isinstance(o, RehearsalOutcome)
        real = self.r.real[name]
        events: list[dict[str, Any]] = []
        ladder = RecoveryLadder.from_config(
            name,
            self.r.recovery[name],
            alarm=lambda text: self._note(f"WARNING: {text}"),
            event=lambda what, **kw: events.append({"what": what, **kw}),
        )
        tl = Timeline(maxlen=10000)
        for kind in kinds:
            if kind not in ladder.policies:
                o.preflight_recovery.append(
                    {
                        "telescope": name,
                        "device": kind,
                        "tried": [],
                        "recovered": False,
                        "why": "no recovery policy for it",
                    }
                )
                continue
            # The mount always through a guard of its own (never a real
            # Park): the ladder's telescope, or what a power cycle's guards
            # and a PWI restart read and reinitialize.
            guard = MountGuard(
                {name: {"telescope": real.telescope}},
                limits=(MIN_ALT, MAX_ALT),
                site=(MINERVA.latitude, MINERVA.longitude),
                clock=self.clock,
                recovery={name},
            ).start()
            tel_owner = DeviceOwner(
                f"{name}.telescope",
                lambda a=guard.address: AlpacaDevice(a, "telescope", 0),
                tl,
                default_timeout=30.0,
            )
            tel = tel_owner.grant(f"{name}-preflight-recovery")
            if kind == "telescope":
                owner, grant = tel_owner, tel
            else:
                ep = getattr(real, kind)
                owner = DeviceOwner(
                    f"{name}.{kind}",
                    lambda a=ep.address, k=kind, n=ep.number: AlpacaDevice(a, k, n),
                    tl,
                    default_timeout=30.0,
                )
                grant = owner.grant(f"{name}-preflight-recovery")
            cam_owner: DeviceOwner | None = None
            cam = grant if kind == "camera" else None
            if cam is None:
                cam_owner = DeviceOwner(
                    f"{name}.camera",
                    lambda a=real.camera.address, n=real.camera.number: AlpacaDevice(
                        a, "camera", n
                    ),
                    tl,
                    default_timeout=30.0,
                )
                cam = cam_owner.grant(f"{name}-preflight-recovery")

            async def others(device: str, member: str, tel=tel, cam=cam) -> Any:
                # Reads only, for the power cycle's guards.
                if device == "telescope":
                    return await tel.get(member)
                if device == "camera":
                    return await cam.get(member)
                return None

            if "powercycle" in ladder.policies[kind].steps:
                # As the sequencer does before its ladder: the telescope made
                # safe -- here the guard's park, stopped where it is -- so
                # the power cycle's requires_parked can hold.
                try:
                    await tel.call("Park")
                except Exception as exc:  # a mount that does not answer
                    log.warning("%s: preflight park (the guard's stop) failed: %s", name, exc)
            try:
                res = await ladder.recover(
                    kind,
                    reconnect=lambda o_=owner: o_.reconnect("recovery"),
                    probe=lambda m, g=grant: g.get(m),
                    others=others,
                    call=lambda m, *a, g=grant: g.call(m, *a),
                    mount=None
                    if kind == "telescope"
                    else MountAccess(
                        reconnect=lambda o_=tel_owner: o_.reconnect("recovery"),
                        probe=lambda m, g=tel: g.get(m),
                        call=lambda m, *a, g=tel: g.call(m, *a),
                    ),
                )
            finally:
                owner.reconnect("preflight recovery done")
                if owner is not tel_owner:
                    tel_owner.reconnect("preflight recovery done")
                if cam_owner is not None:
                    cam_owner.reconnect("preflight recovery done")
                guard.stop()
                o.recovery_commands += [dict(x) for x in guard.recovery_commands]
                o.refused += [dict(x) for x in guard.refused]
            o.preflight_recovery.append(
                {
                    "telescope": name,
                    "device": kind,
                    "tried": [f"{rung}: {how}" for rung, how in res.tried],
                    "recovered": res.recovered,
                    "events": events[:],
                }
            )

    async def _start_spectrograph(self) -> None:
        if not self.r.kiwispec_url:
            await super()._start_spectrograph()
            return
        self.kiwi_sim = None  # the real spectrograph: nothing simulated

    def _spectrograph_url(self) -> str:
        return (self.r.kiwispec_url or "").rstrip("/") or super()._spectrograph_url()

    def _guider_config(self, name: str, cfg: dict[str, Any]) -> dict[str, Any]:
        if self.r.catalog_guide is None:
            return cfg
        # The real FAU's geometry; full-frame acquisition, like the real one.
        fau = fau_example(name)
        fx, fy = fau["fiber"]
        dx, dy = FAU_POINTING_OFFSET
        cfg["guide"].pop("acq_roi", None)
        cfg["guide"]["plate_scale"] = fau["plate_scale"]
        cfg["sim"].update(
            sensor=list(FAU_SENSOR),
            star=[fx + dx, fy + dy],
            fiber={**cfg["sim"]["fiber"], "x": fx, "y": fy},
            sky={
                # Cached by warm_catalog: the guider never downloads.
                "catalog": {**self.r.catalog_guide, "fetch": False},
                "plate_scale": fau["plate_scale"],
                "pointing_offset": [dx, dy],
                "match_radius": CATALOG_MATCH_RADIUS,
                "site": [MINERVA.latitude, MINERVA.longitude],
            },
        )
        return cfg

    def _start_telescopes(self) -> None:
        # Only the real telescopes: no simulated stand-in (module doc).
        self.guard = MountGuard(
            {
                name: {"telescope": r.telescope, "focuser": r.focuser, "rotator": r.rotator}
                for name, r in self.r.real.items()
            },
            limits=(MIN_ALT, MAX_ALT),
            site=(MINERVA.latitude, MINERVA.longitude),
            clock=self.clock,
            events=self.outcome.mount_events,
            az_windows=self.r.az_windows,
            recovery=set(self.r.recovery) & set(self.r.real),
        ).start()
        self._stack.callback(self.guard.stop)
        for name in self.r.real:
            # No simulated devices: the guider is the only simulated piece.
            self.telescopes[name] = Telescope(name, None, None, None)  # type: ignore[arg-type]

    def _enclosure(self) -> dict[str, Any]:
        cfg = self.r.site()
        cooling = self.r.cooling
        cfg.pop("_note", None)
        assert self.guard is not None
        cfg["devices"] = {
            "dome": self.aqawan.address,
            "safetymonitor": self.bridge_address,
            "observingconditions": self.bridge_address,
        }
        limits = {"min_alt": MIN_ALT, "max_alt": MAX_ALT}
        tels: dict[str, Any] = {}
        for name in self.r.active:
            r = self.r.real[name]
            g = self.guard.spec(name)
            tels[name] = {
                "telescope": g,
                "camera": {"address": str(r.camera)},
                "focuser": g,
                "limits": limits,
            }
            if r.rotator is not None:
                tels[name]["rotator"] = g
            if name in cooling:
                # The site config's own entry, as production (docs/cooling.md).
                tels[name]["camera"]["cooling"] = cooling[name]
        cfg["telescopes"] = tels
        cfg["safety"].update(
            poll_interval=0.2,
            read_timeout=2.0,
            stale_after=5.0,
            reopen_hold=self.s.reopen_hold,
            lease_ttl=10.0,
            shutter_timeout=5.0,
            dome_timeout=4.0,
            park_wait=30.0,
            heartbeat_interval=1.0,
            heartbeat_timeout=10.0,
        )
        cfg["mode"] = "robotic"
        cfg["mode_file"] = str(Path(self.out).resolve() / "mode.json")
        return cfg

    def _sequencer_config(self, plan: dict[str, Any]) -> dict[str, Any]:
        cfg = super()._sequencer_config(plan)
        # Real mounts and cameras: real slews, readouts and downloads.
        cfg["command_timeout"] = 30.0
        cfg["lease_client"] = {"timeout": 3.0, "poll": 0.5, "retry": 0.5}
        cfg["sequencer"].update(
            poll_interval=0.5,
            slew_timeout=300.0,
            readout_margin=120.0,
            lease_renew_interval=2.0,
            cancel_ack_timeout=30.0,
            park_timeout=60.0,
            error_backoff=30.0,
            idle_release_after=600.0,
            plan_timeout=30.0,
            spectrum_ready_timeout=300.0,
            spectrum_check_interval=2.0,
            spectrum_poll=1.0,
            spectrum_margin=120.0,
            locate_timeout=30.0,
            spectrograph_abort_wait=10.0,
        )
        # Real time: the guiders get production's acquire_timeout (120 s,
        # robofast.guider.service.GuiderRemote), not the simulated night's
        # 30 s: night1108 timed out a faint (G~10) acquisition at 10 s while
        # its acquisitions took 8-10 s under load.
        for name in self.telescopes:
            guider = cfg["telescopes"][name].get("guider")
            if isinstance(guider, dict):
                guider["acquire_timeout"] = 120.0
        # Each real telescope's recovery ladder, as in production.
        for name, policy in self.r.recovery.items():
            if name in self.r.real:
                cfg["telescopes"][name]["recovery"] = policy
        # Dark frames: nothing measures them (no FWHM, no plate solving).
        cfg["images"].update(
            imagebytes=True,
            measure_fwhm=False,
            solve=None,
            download_timeout_base=60.0,
            download_min_rate=2e5,
            telemetry_timeout=30.0,
        )
        return cfg

    def _build(self, tag: str, plan_entry: dict[str, Any], plan: Any = None) -> Sequencer:
        from robofast.sequencer_service import build

        cfg = self._sequencer_config(plan_entry)
        (self.out / f"sequencer-{tag}.json").write_text(json.dumps(cfg, indent=1, default=str))
        tl = Timeline(maxlen=200000)
        seq, remote = build(cfg, tl, plan=plan, base=self.out)
        seq._remote = remote  # type: ignore[attr-defined]
        # Every unit is real: its camera from the config, no autofocus.
        self.outcome.runs[tag] = seq
        self.outcome.timelines[tag] = tl
        return seq

    # -- the night -------------------------------------------------------------------

    def _night_end(self, start: datetime, sun_limit: float = -12.0) -> datetime:
        """The night's end: ``duration`` after ``start`` or morning twilight
        (the Sun above ``sun_limit`` and rising), whichever first."""
        r = self.r
        end = None if r.duration is None else start + timedelta(seconds=r.duration * r.scale)
        if not r.ignore_twilight:
            dawn = morning_twilight(start, sun_limit)
            if end is None or dawn < end:
                end = dawn
        assert end is not None  # RehearsalSettings: no duration only with twilight
        return end

    def _plan(self) -> tuple[dict[str, Any], datetime]:
        r = self.r
        start = self.clock()
        if r.dispatch is not None:
            entry = json.loads(json.dumps(r.dispatch))
        else:
            entry = json.loads((SITES / "dispatch.example.json").read_text())
        entry.pop("_note", None)
        sun_limit = float(entry.get("max_sun_alt", -12.0))
        end = self._night_end(start, sun_limit)
        if not r.ignore_twilight:
            if r.duration is None or end < start + timedelta(seconds=r.duration * r.scale):
                self._note(f"the rehearsal's night ends at morning twilight, {end:%H:%M} UTC")
            sun = sky.sky_now(MINERVA, start).sun_alt
            if sun > sun_limit:
                self._note(
                    f"the Sun is at {sun:.1f} deg: nothing is observed until it is below"
                    f" {sun_limit:g} (--ignore-twilight observes now; the enclosure is closed)"
                )
        if r.requests is not None:
            groups, notes = rehearsal_requests(r.requests, r.active)
            for n in notes:
                self._note(n)
            self.outcome.targets = request_targets(groups)
        else:
            targets = observable(
                catalog(),
                start,
                end,
                ignore_twilight=r.ignore_twilight,
                az_window=_az_intersection(r),
            )
            self.outcome.targets = targets
            groups = make_requests(r, start, end, targets, note=self._note)
        if entry.pop("imports", None):
            self._note("dispatch: 'imports' ignored (the rehearsal observes only its requests)")
        entry.update(
            requests=groups,
            state=str(self.out / "dispatch-state.json"),
            too_dropbox=str(self.out / "too-dropbox"),
            record={"dir": str(self.out / "plans")},
            idle_poll=r.idle_poll,
            too_poll=5.0,
            reserve_timeout=120.0 * r.scale,
        )
        if r.ignore_twilight:
            entry["max_sun_alt"] = 90.0
        # Exactly the night's telescopes (the example lists Aqawan 1's).
        entry["telescopes"] = dispatch_telescopes(entry, r.active)
        for name, lim in entry["telescopes"].items():
            lim.pop("filters", None)  # no filter wheel in the rehearsal
            # Never a lamp frame or a sequence (which may switch one).
            lim.update(lamps=[], sequences=[])
            lim.update(min_alt=MIN_ALT + ALT_MARGIN / 2, max_alt=MAX_ALT - ALT_MARGIN / 2)
            window = r.az_windows.get(name)
            if window is not None:
                # The scheduler sends this telescope only targets its guard
                # lets it slew to; another telescope takes the rest.
                lim.update(min_az=window[0] + AZ_MARGIN, max_az=window[1] - AZ_MARGIN)
        return entry, end

    async def run(self) -> RehearsalOutcome:  # type: ignore[override]
        """The night; a real night (``real_night``) as production runs it:
        evening calibrations (Sun above 0), the wait for the Sun below -6,
        the night (until morning twilight), morning calibrations (Sun above
        -12). The end action follows (``close``)."""
        r = self.r
        o = self.outcome
        assert isinstance(o, RehearsalOutcome)
        if r.calibration is not None:
            await self._calibrations("evening")
        if r.real_night and not r.ignore_twilight:
            await self._wait_for_dusk()
        await self._night()
        if r.calibration is not None:
            await self._calibrations("morning")
            o.t_end = time.monotonic()
            o.dome_log = list(self.aqawan_sim.log)
            self._collect_spectrograph_files()
        return o

    async def _calibrations(self, tag: str) -> None:
        """The calibration plan (``--calibration``), as production's
        ``tag`` run: only if the Sun is above its limit; dark frames only
        (:func:`rehearsal_calibration`); through the same guarded devices.
        A failure is a problem, and the night goes on (as production's)."""
        r = self.r
        o = self.outcome
        assert isinstance(o, RehearsalOutcome) and r.calibration is not None
        limit = EVENING_CAL_SUN if tag == "evening" else MORNING_CAL_SUN
        sun = sky.sky_now(MINERVA, self.clock()).sun_alt
        if not sun > limit:
            o.calibrations[tag] = f"skipped: the Sun at {sun:.1f} deg, not above {limit:g}"
            self._note(f"{tag} calibrations {o.calibrations[tag]} (as production)")
            return
        entry, notes = rehearsal_calibration(r.calibration, r.active)
        for n in notes:
            self._note(n)
        bound = calibration_seconds(entry)
        self._note(
            f"{tag} calibrations ({r.sources.get('calibration', 'calibration plan')}): biases"
            f" {entry.get('biases', 0)}, darks {entry.get('darks', [])}, spectrograph"
            f" {[(f['kind'], f.get('exptime'), f.get('n')) for f in entry['spectrograph']]}"
            f" (at most {bound / 60:.0f} min)"
        )
        seq = self._build(tag, entry)
        n_errors = len(o.errors)
        try:
            await self._run(seq, bound)
        except Exception as exc:
            o.calibrations[tag] = f"failed: {exc!r}"
            o.errors.append(f"{tag} calibrations failed: {exc!r}")
            log.exception("%s calibrations failed", tag)
            self._note(f"WARNING: {tag} calibrations failed ({exc!r}); going on")
            return
        if len(o.errors) > n_errors:  # _run's bound: cut short
            o.calibrations[tag] = f"failed: {o.errors[-1]}"
            self._note(f"WARNING: {tag} calibrations {o.calibrations[tag]}; going on")
            return
        o.calibrations[tag] = "done"
        self._note(f"{tag} calibrations done")

    async def _wait_for_dusk(self) -> None:
        """Until the Sun is below -6 deg, as production's sequencer
        (``robofast.when --sun-below -6``); at once if it already is."""
        when = sun_crossing(self.clock(), NIGHT_START_SUN)
        if when <= self.clock():
            return
        self._note(
            f"waiting for the Sun below {NIGHT_START_SUN:g} deg, at {when:%H:%M} UTC (as"
            " production's sequencer)"
        )
        while (left := (when - self.clock()).total_seconds()) > 0:
            await asyncio.sleep(min(30.0, max(0.05, left / self.r.scale)))

    def _collect_spectrograph_files(self) -> None:
        if self.kiwi_sim is not None:
            self.outcome.spectrograph_files = {
                k: {kk: vv for kk, vv in v.items() if kk != "data"}
                for k, v in self.kiwi_sim.files.items()
            }

    async def _night(self) -> None:
        """The dispatch night (``RehearsalEnd``)."""
        o = self.outcome
        assert isinstance(o, RehearsalOutcome)
        entry, end = self._plan()
        o.start_utc, o.end_utc = self.clock(), end
        if self.r.requests is not None:
            what = (
                f"{len(entry['requests'])} request groups from"
                f" {self.r.sources.get('requests', 'the request file')}"
            )
        else:
            n_spec = sum(1 for g in entry["requests"] if g["id"].startswith("REH"))
            what = f"{n_spec} spectra, {len(entry['requests']) - n_spec} imaging requests"
        self._note(
            f"rehearsal from {o.start_utc:%Y-%m-%d %H:%M:%S} to {end:%H:%M:%S} UTC: {what} on"
            f" {', '.join(t['name'] for t in o.targets[:8])}"
            + (f" (and {len(o.targets) - 8} more)" if len(o.targets) > 8 else "")
        )
        for name in self.r.real:
            self._note(
                f"{name}: autofocus skipped (real camera, enclosure closed: dark frames cannot be"
                " focused)"
            )
        dispatch = dispatch_from_config(
            {k: v for k, v in entry.items() if k != "type"},
            self.r.active,
            base=self.out,
            clock=self.clock,
        )
        plan = ender = RehearsalEnd(
            dispatch, dispatch, end, self.clock, when_done=not self.r.real_night
        )
        seq = self._build("night", entry, plan=plan)
        if self.s.console_port is not None:
            await self._start_console()
        self.dispatch = dispatch
        watch = asyncio.create_task(self._watch(seq), name="rehearsal-watch")
        # The night ends by itself (RehearsalEnd); this bound is a safety net.
        longest = max(self.r.exptime, longest_exposure(entry["requests"]))
        bound = (end - o.start_utc).total_seconds() / self.r.scale + max(900.0, 3 * longest)
        try:
            await self._run(seq, bound)
        finally:
            watch.cancel()
            with contextlib.suppress(BaseException):
                await watch
        o.why_end = ender.why
        if not o.why_end and seq.timeline.events("plan_exhausted", SEQUENCER):
            # The dispatch scheduler's own end of the night (as production's).
            o.why_end = "the dispatch plan ended the night (morning twilight)"
        o.why_end = o.why_end or "the sequencer stopped"
        o.statuses = {
            c.id: str(c.status) for g in dispatch.groups.values() for c in g.configurations()
        }
        with contextlib.suppress(TimeoutError):
            await self._until(lambda: self.aqawan_sim.closed(), 60, "the simulated roof closed")
        o.t_end = time.monotonic()
        o.dome_log = list(self.aqawan_sim.log)
        self._collect_spectrograph_files()
        for f in sorted((self.out / "plans").glob("*.jsonl")):
            o.plan_record += read_record(f)

    async def _watch(self, seq: Sequencer) -> None:
        """Print the night's progress (spectra, slews, frames) as it goes."""
        tl = seq.timeline
        seen = 0
        nslews = 0
        while True:
            await asyncio.sleep(2.0)
            for e in tl.entries()[seen:]:
                d = e.detail
                if e.kind != "event":
                    continue
                if e.what == "spectrum_done":
                    self._note(
                        f"spectrum {d['file']} ({','.join(d['telescopes'])}, {d['ended_by']})"
                    )
                elif e.what == "frame_written":
                    self._note(f"{d['telescope']}: frame {d['file']}")
                elif e.what in (
                    "telescope_error",
                    "recovery_start",
                    "recovery_step",
                    "recovery_done",
                    "cooling_set",
                    "cooling_unsupported",
                    "cooling_not_settled",
                    "cooling_fault",
                    "cooling_recovered",
                    "cooling_not_recovered",
                    "camera_disabled",
                    "giving_up",
                    "plan_exhausted",
                    "observe_start",
                    "lease_released",
                ):
                    self._note(f"{e.what} {d}")
            seen = len(tl.entries())
            if self.guard is not None:
                for rec in self.guard.slews[nslews:]:
                    if "seconds" not in rec and "error" not in rec:
                        break
                    nslews += 1
                    self._note(
                        f"{rec['telescope']}: slew to RA {rec['ra']:.4f} h Dec {rec['dec']:+.3f}"
                        f" (alt {rec['alt']:.1f}) in {rec.get('seconds', '?')} s,"
                        f" pointing error {rec.get('error_arcsec', rec.get('error'))} arcsec"
                    )

    # -- the end ---------------------------------------------------------------------

    def end_action(self) -> None:
        """Lock the guard; every real mount: AbortSlew, tracking off, then the
        end action (module doc). Runs once, whatever happened before."""
        if self._ended or not self.outcome.preflight:  # refused: nothing touched
            return
        self._ended = True
        o = self.outcome
        assert isinstance(o, RehearsalOutcome)
        if self.guard is not None:
            self.guard.lock()
            o.slews = [dict(x) for x in self.guard.slews]
            o.refused += [dict(x) for x in self.guard.refused]
            o.recovery_commands += [dict(x) for x in self.guard.recovery_commands]
        act = self.r.end_action
        with httpx.Client(trust_env=False, timeout=30.0) as c:
            for name, r in self.r.real.items():
                url = r.telescope.url("telescope")
                rec: dict[str, Any] = {"action": str(act)}
                o.end[name] = rec
                try:
                    with contextlib.suppress(Exception):
                        _alpaca_put(c, url + "/abortslew")
                    _alpaca_put(c, url + "/tracking", Tracking=False)
                    if act.kind == "altaz":
                        _alpaca_put(c, url + "/slewtoaltazasync", Azimuth=act.az, Altitude=act.alt)
                        deadline = time.monotonic() + self.r.end_slew_timeout
                        # Arrived means there (by position), not just Slewing
                        # false: night 1107's PWI2 said done mid-slew, and the
                        # tracking off sent then halted it short. Tracking off
                        # goes only to a mount verified on the target.
                        while _alpaca_get(c, url + "/slewing") or not _at_altaz(c, url, act):
                            if time.monotonic() > deadline:
                                here = [_alpaca_get(c, url + m) for m in ("/altitude", "/azimuth")]
                                raise TimeoutError(
                                    f"not at alt {act.alt:g} az {act.az:g} after"
                                    f" {self.r.end_slew_timeout} s (at alt, az {here});"
                                    " tracking left as is"
                                )
                            time.sleep(0.5)
                        with contextlib.suppress(Exception):  # some mounts track after a slew
                            _alpaca_put(c, url + "/tracking", Tracking=False)
                    for m in ("tracking", "altitude", "azimuth", "atpark"):
                        rec[m] = _alpaca_get(c, url + "/" + m)
                except Exception as exc:
                    rec["error"] = repr(exc)
                    o.errors.append(f"{name}: end action {act}: {exc!r}")
                self._note(f"{name}: end action {act}: {rec}")

    async def close(self) -> None:
        try:
            await asyncio.to_thread(self.end_action)
        finally:
            await super().close()


def _at_altaz(c: httpx.Client, url: str, act: Any, tol: float = 0.5) -> bool:
    """The mount reads within ``tol`` deg of the end action's alt/az."""
    alt, az = _alpaca_get(c, url + "/altitude"), _alpaca_get(c, url + "/azimuth")
    return abs(alt - act.alt) <= tol and abs((az - act.az + 180.0) % 360.0 - 180.0) <= tol


# -- checks and the report ------------------------------------------------------------------


def slew_problems(slews: list[dict[str, Any]], tl: Timeline) -> list[str]:
    """The guard's slews out of the altitude limits, or that never ended.

    A slew cut short is not one that hung: by a device failure (the
    sequencer's ``telescope_error`` for that telescope, then its recovery)
    or by a cancel (``cancel_requested``: the enclosure went unsafe or the
    night ended, and the cleanup aborted the slew) before that telescope's
    next slew. night1121, 03:27 UTC: a slew started 0.6 s before an unsafe
    cancel was reported as never ending."""
    bad: list[str] = []
    errors = tl.events("telescope_error", SEQUENCER)
    cancels = tl.events("cancel_requested", SEQUENCER)
    for r in slews:
        if not MIN_ALT <= r["alt"] <= MAX_ALT:
            bad.append(f"{r['telescope']}: slew to altitude {r['alt']:.1f}")
        if "seconds" in r:
            continue
        nxt = min(
            (x["t"] for x in slews if x["telescope"] == r["telescope"] and x["t"] > r["t"]),
            default=math.inf,
        )
        cut = any(
            e.detail.get("telescope") == r["telescope"] and r["t"] <= e.t <= nxt for e in errors
        ) or any(r["t"] <= e.t <= nxt for e in cancels)
        if not cut:
            bad.append(f"{r['telescope']}: a slew never reported its end ({r['utc']})")
    return bad


def check(o: RehearsalOutcome) -> list[str]:
    """What went wrong in the rehearsal, as text (empty: all fine)."""
    bad: list[str] = list(o.errors)
    s = o.rehearsal
    assert s is not None
    for name, why in sorted(s.dropped.items()):
        bad.append(f"{name} dropped at the preflight (its recovery ladder did not help): {why}")
    tl = o.timelines.get("night")
    if tl is None:
        return [*bad, "no night run"]

    def ev(what: str) -> list[Any]:
        return tl.events(what, SEQUENCER)

    done = ev("spectrum_done")
    if not done:
        bad.append("no spectrum")
    for name in s.real:
        if not any(name in e.detail["telescopes"] for e in done):
            bad.append(f"{name} fed no spectrum")
        if any(e.detail.get("telescope") == name for e in tl.events("autofocus_done")):
            bad.append(f"{name}: autofocus ran on a real camera")
    if not ev("plan_exhausted"):
        bad.append("the night did not end by itself")
    if any(u.gave_up for u in o.runs["night"].units.values()):
        bad.append("a telescope gave up")
    for u in o.runs["night"].units.values():
        if u.camera_disabled is not None:
            bad.append(f"{u.name}: camera disabled ({u.camera_disabled[:200]})")
    for name, rec in o.end.items():
        if rec.get("error"):
            continue  # in o.errors
        if rec.get("tracking"):
            bad.append(f"{name}: still tracking after the end action")
        if s.end_action.kind == "altaz":
            alt, az = rec.get("altitude"), rec.get("azimuth")
            daz = abs(((az or 0) - s.end_action.az + 180) % 360 - 180)
            if alt is None or abs(alt - s.end_action.alt) > 2 or daz > 2:
                bad.append(f"{name}: at alt {alt} az {az} after the end action {s.end_action}")
    # The guard: nothing refused, every slew within the limits and ended.
    for r in o.refused:
        bad.append(f"{r['telescope']} {r['device']}: {r['member']} refused ({r['why']})")
    bad += slew_problems(o.slews, tl)
    # Safety: never a spectrum unguided, every abort before a park, every
    # park before the (simulated) roof closes. The guard parks at once
    # (tracking off), so "still parking" cannot happen.
    bad += [v for v in safety_violations(o) if "still parking" not in v]
    bad += output_problems(o)
    bad += calibration_problems(o)
    return bad


def calibration_problems(o: RehearsalOutcome) -> list[str]:
    """A real night's calibrations: each run or skipped as production would
    (Sun conditions), no lease taken, dark frames only (never a lamp or the
    slit-flat LED)."""
    s = o.rehearsal
    assert s is not None
    if s.calibration is None:
        return []
    bad = []
    for tag in ("evening", "morning"):
        what = o.calibrations.get(tag)
        if what is None:
            continue  # the night did not get that far (its error is reported)
        if what.startswith("failed"):
            bad.append(f"{tag} calibrations {what}")
        tl = o.timelines.get(tag)
        if tl is None:
            continue
        if tl.events("observe_start", SEQUENCER):
            bad.append(f"{tag} calibrations took a lease")
        kinds = [r.get("kind") for r in o.runs[tag].spectrum_records]
        if any(k not in DARK_KINDS for k in kinds):
            bad.append(f"{tag} calibrations: spectrograph frames {kinds} (dark frames only)")
    for name, f in o.spectrograph_files.items():
        h = f.get("header") or {}
        kind = (h.get("TESTTYP") or h.get("IMAGETYP") or [None])[0]  # test frames: TESTTYP
        if kind not in ("science", "bias", "dark", None):
            bad.append(f"{name}: a {kind} frame (a rehearsal takes no lamp or LED frame)")
    return bad


def frames(o: RehearsalOutcome, tag: str = "night") -> list[dict[str, Any]]:
    """Every FITS frame of the night (or of the ``tag`` run: ``evening``,
    ``morning`` calibrations) with its header's pointing and the timeline's
    download (seconds, bytes)."""
    from astropy.io import fits

    tl = o.timelines[tag]
    downloads: dict[str, list[Any]] = {}
    for e in tl.events("image_downloaded"):
        downloads.setdefault(e.detail["telescope"], []).append(e.detail)
    out = []
    counts: dict[str, int] = {}
    for e in tl.events("frame_written"):
        d = e.detail
        name = d["telescope"]
        k = counts.get(name, 0)
        counts[name] = k + 1
        dl = (downloads.get(name) or [])[k] if k < len(downloads.get(name) or []) else {}
        path = o.out / "data" / d["file"]
        rec: dict[str, Any] = {
            "telescope": name,
            "file": d["file"],
            "path": path,
            **{
                "download_s": dl.get("seconds"),
                "bytes": dl.get("bytes"),
                "transfer": dl.get("transfer"),
            },
        }
        try:
            h = fits.getheader(path, ext=1 if str(path).endswith(".fz") else 0)
            for kw in (
                "IMAGETYP",
                "TESTTYP",
                "EXPTIME",
                "DATE-OBS",
                "RA",
                "DEC",
                "OBJRA",
                "OBJDEC",
                "ALT",
                "AZ",
            ):
                rec[kw] = h.get(kw)
        except Exception as exc:
            rec["error"] = repr(exc)
        out.append(rec)
    return out


def output_problems(o: RehearsalOutcome) -> list[str]:
    """Sidecars for every spectrum; every real camera's frames on disk with
    the mount's pointing; one night name."""
    bad = []
    s = o.rehearsal
    assert s is not None
    data = o.out / "data"
    science = [
        json.loads(p.read_text()) for p in sorted(data.glob("minerva/kiwispec/n*/*.fits.json"))
    ]
    science = [r for r in science if r.get("kind") == "science"]
    n_done = len(o.timelines["night"].events("spectrum_done", SEQUENCER))
    if len(science) != n_done:
        bad.append(f"{len(science)} science sidecars for {n_done} spectra")
    for r in science:
        if r.get("test") is not True or ".test." not in str(r.get("file")):
            bad.append(f"{r['file']}: a rehearsal spectrum not marked as a test frame")
        b = r.get("barycentric") or {}
        if not b.get("bjd_tdb") or abs(b.get("barycentric_correction", 1e9)) > 31000:
            bad.append(f"{r['file']}: no barycentric correction")
        if not r.get("guide"):
            bad.append(f"{r['file']}: no guide statistics")
    fr = frames(o)
    taken = {n for n in s.real if any(f["telescope"] == n for f in fr)}
    imaging = [c for c in o.statuses if c.startswith("IMG-") and o.statuses[c] == "COMPLETED"]
    for name in s.real:
        if any(c.startswith(f"IMG-{name}-") for c in imaging) and name not in taken:
            bad.append(f"{name}: imaging completed but no frame on disk")
    calib = [f for tag in ("evening", "morning") if tag in o.timelines for f in frames(o, tag)]
    for f in fr + calib:
        if not f.get("error") and (f.get("IMAGETYP") != "test" or ".test." not in f["file"]):
            bad.append(f"{f['file']}: a rehearsal frame not marked as a test frame")
    for f in fr:
        if f["telescope"] not in s.real or f.get("TESTTYP", f.get("IMAGETYP")) != "LIGHT":
            continue
        if f.get("error"):
            bad.append(f"{f['file']}: {f['error']}")
            continue
        if f.get("RA") is None or f.get("DEC") is None:
            bad.append(f"{f['file']}: no mount pointing in the header")
        elif f.get("OBJRA") is not None:
            sep = separation(f["RA"] / 15, f["DEC"], f["OBJRA"] / 15, f["OBJDEC"]) / 3600
            if sep > 1.0:
                bad.append(f"{f['file']}: the mount was {sep:.2f} deg from the target")
    if not list(data.glob("minerva/t*/n*/*.frames.jsonl")) and fr:
        bad.append("no frame index")
    names = night_names(o)
    if len(names) > 1:
        bad.append(f"night names {names}: expected one")
    return bad


def summary(o: RehearsalOutcome) -> str:
    s = o.rehearsal
    assert s is not None
    lines = [
        f"rehearsal {o.start_utc:%Y-%m-%d %H:%M:%S} .. {o.end_utc:%H:%M:%S} UTC, runtime"
        f" {o.runtime:.0f} s (clock x{s.scale:g}); real: {', '.join(sorted(s.real))};"
        f" ended: {o.why_end}"
    ]
    for name, why in sorted(s.dropped.items()):
        lines.append(f"DROPPED at the preflight: {name}: {why}")
    for rec in o.preflight_recovery:
        lines.append(
            f"preflight recovery {rec['telescope']} {rec['device']}:"
            f" {'recovered' if rec['recovered'] else 'NOT recovered'}"
            f" ({'; '.join(rec['tried']) or rec.get('why', '')})"
        )
    night = o.timelines.get("night")
    if night is not None:
        done = night.events("spectrum_done", SEQUENCER)
        lines.append(f"spectra: {len(done)}")
        for e in done:
            d = e.detail
            lines.append(
                f"  {d['spectrum']:<40} {','.join(d['telescopes']):<6} -> "
                f"{','.join(d['telescopes_end']):<6} {d['ended_by']:<6} {d['file']}"
            )
        for e in night.events("recovery_done", SEQUENCER):
            d = e.detail
            lines.append(
                f"recovery {d['telescope']} {d['device']}:"
                f" {'recovered' if d['recovered'] else 'NOT recovered'} ({'; '.join(d['tried'])})"
            )
        for what in (
            "cooling_set",
            "cooling_unsupported",
            "cooling_not_settled",
            "cooling_fault",
            "cooling_recovered",
            "cooling_not_recovered",
            "camera_disabled",
        ):
            for e in night.events(what, SEQUENCER):
                d = e.detail
                lines.append(
                    f"{what} {d.get('telescope')}: "
                    + ", ".join(f"{k} {v}" for k, v in d.items() if k not in ("telescope", "level"))
                )
    lines.append(
        "requests at the end: " + ", ".join(f"{k} {v}" for k, v in sorted(o.statuses.items()))
    )
    lines.append(f"slews (real mounts, through the guard): {len(o.slews)}")
    for r in o.slews:
        lines.append(
            f"  {r['utc'][11:19]} {r['telescope']} RA {r['ra']:8.4f} h Dec {r['dec']:+8.3f}"
            f" alt {r['alt']:5.1f}  {r.get('seconds', '?'):>6} s  error"
            f" {r.get('error_arcsec', r.get('error', '?'))} arcsec"
        )
    errs = [r["error_arcsec"] for r in o.slews if "error_arcsec" in r]
    if errs:
        lines.append(f"  pointing error: median {np.median(errs):.1f}, max {max(errs):.1f} arcsec")
    if night is not None:
        fr = frames(o)
        lines.append(f"frames: {len(fr)}")
        for f in fr:
            rate = (
                f"{f['bytes'] / f['download_s'] / 1e6:6.2f} MB/s"
                if f.get("bytes") and f.get("download_s")
                else "      ?"
            )
            pointing = (
                f"RA {f['RA']:9.4f} Dec {f['DEC']:+8.4f} deg"
                if f.get("RA") is not None
                else "no pointing"
            )
            lines.append(
                f"  {f['telescope']} {f['file']}  exptime {f.get('EXPTIME')}  download"
                f" {f.get('download_s')} s ({rate}, {f.get('transfer')})  {pointing}"
            )
    if o.recovery_commands:
        lines.append(
            "recovery commands to real mounts: "
            + ", ".join(f"{r['telescope']} {r['what']}" for r in o.recovery_commands)
        )
    if o.refused:
        lines.append(f"refused by the guard: {len(o.refused)}")
        for r in o.refused:
            lines.append(
                f"  {r['telescope']} {r['device']} {r['member']} {r['params']}: {r['why']}"
            )
    for tag, what in o.calibrations.items():
        lines.append(f"{tag} calibrations: {what}")
        if tag in o.timelines:
            fr = frames(o, tag)
            kinds = [r.get("kind") for r in o.runs[tag].spectrum_records]
            lines.append(f"  camera frames {len(fr)}; spectrograph frames {kinds}")
    if o.report is not None:
        lines.append(f"morning report: {o.report}")
    moves = [c for _, c in o.dome_log if c.startswith(("OPEN", "CLOSE"))]
    lines.append(f"simulated roof: {' '.join(moves)}")
    for name, rec in sorted(o.end.items()):
        lines.append(f"end action {name}: {rec}")
    return "\n".join(lines)


def morning_report(o: RehearsalOutcome) -> Path | None:
    """A real night's morning report (robofast.morning; docs/morning_report.md)
    on the rehearsal's own files: ``report-<night>.md`` in its output
    directory. None if there is no night's data; never raises."""
    from robofast.morning import build_report, gather, render_markdown

    out = o.out
    try:
        nights = sorted({p.name for p in (out / "data").glob("minerva/*/n2*") if p.is_dir()})
        if not nights:
            return None
        night = nights[-1]
        logs = [p for p in [out / "supervisor.log", *sorted(out.glob("sequencer-*.log"))]]
        inp = gather(
            night,
            out / "data",
            plan_records=sorted((out / "plans").glob("*.jsonl")),
            logs=[p for p in logs if p.exists()],
        )
        rep = build_report(inp)
        (out / f"report-{night}.json").write_text(json.dumps(rep, indent=1, default=str))
        path = out / f"report-{night}.md"
        path.write_text(render_markdown(rep))
        return path
    except Exception as exc:
        log.warning("the morning report failed: %r", exc)
        return None


async def rehearse(out: Path, settings: RehearsalSettings) -> RehearsalOutcome:
    night = Rehearsal(out, settings)
    try:
        await night.start()
        outcome = await night.run()
    finally:
        await night.close()
    if night.r.real_night:
        assert isinstance(outcome, RehearsalOutcome)
        outcome.report = await asyncio.to_thread(morning_report, outcome)
    return outcome


# -- the command line -----------------------------------------------------------------------


def parse_duration(text: str) -> float:
    """``2h``, ``90m``, ``45s``, ``1h30m`` or plain seconds."""
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return float(text)
    m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?", text)
    if not m or not any(m.groups()):
        raise argparse.ArgumentTypeError(f"duration {text!r}: e.g. 2h, 90m, 1h30m")
    h, mi, sec = (float(g or 0) for g in m.groups())
    return h * 3600 + mi * 60 + sec


def _named(values: list[str], what: str, form: str = "NAME=HOST:PORT/N") -> dict[str, str]:
    out = {}
    for v in values or []:
        name, eq, spec = v.partition("=")
        if not eq or not name or not spec:
            raise RehearsalRefused(f"--{what} {v!r}: expected {form}")
        if name in out:
            raise RehearsalRefused(f"--{what} {name} given twice")
        out[name] = spec
    return out


def _az_windows(specs: list[str], real: dict[str, Any]) -> dict[str, tuple[float, float]]:
    """``NAME=LO,HI`` (deg) for real telescopes."""
    out = {}
    for spec in specs:
        name, _, rng = spec.partition("=")
        try:
            lo, hi = (float(x) for x in rng.split(","))
        except ValueError:
            raise RehearsalRefused(f"--az-window {spec!r}: expected NAME=LO,HI") from None
        if name not in real:
            raise RehearsalRefused(f"--az-window {name}: not a real telescope (--telescope)")
        if not 0 <= lo < hi <= 360:
            raise RehearsalRefused(f"--az-window {spec!r}: need 0 <= LO < HI <= 360")
        if hi - lo <= 2 * AZ_MARGIN:
            raise RehearsalRefused(f"--az-window {spec!r}: narrower than {2 * AZ_MARGIN:g} deg")
        out[name] = (lo, hi)
    return out


def _recovery(specs: list[str], real: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """``--recovery NAME=FILE``: each real telescope's recovery policy (JSON)."""
    out: dict[str, dict[str, Any]] = {}
    for name, path in _named(specs, "recovery", "NAME=FILE").items():
        if name not in real:
            raise RehearsalRefused(f"--recovery {name}: not a real telescope (--telescope)")
        try:
            policy = json.loads(Path(path).read_text())
        except (OSError, ValueError) as exc:
            raise RehearsalRefused(f"--recovery {name}={path}: {exc}") from exc
        if not isinstance(policy, dict):
            raise RehearsalRefused(f"--recovery {name}={path}: not a JSON object")
        out[name] = policy
    return out


def _catalog_config(args: argparse.Namespace) -> dict[str, Any] | None:
    source = getattr(args, "catalog_source", None)
    cache = getattr(args, "catalog_dir", None)
    if not getattr(args, "catalog_guide", False):
        if source or cache:
            raise RehearsalRefused("--catalog-source/--catalog-dir need --catalog-guide")
        return None
    cfg: dict[str, Any] = {"source": source or "gaia"}
    if cache:
        cfg["cache_dir"] = str(Path(cache).resolve())
    return cfg


def settings_from_args(args: argparse.Namespace) -> RehearsalSettings:
    if getattr(args, "cooling", None):
        raise RehearsalRefused(
            "--cooling is gone: each real camera's setpoint comes from its own 'cooling' entry"
            " in the site config (telescopes.<name>.camera.cooling; --site-config, default"
            " sites/minerva/aqawan1.json; docs/cooling.md)"
        )
    if not args.i_know_the_enclosure_is_closed:
        raise RehearsalRefused(
            "this moves real mounts and exposes real cameras: close the enclosure, check it is"
            " closed, and pass --i-know-the-enclosure-is-closed"
        )
    tels = _named(args.telescope, "telescope")
    cams = _named(args.camera, "camera")
    focs = _named(args.focuser, "focuser")
    rots = _named(args.rotator, "rotator")
    if not tels and not cams:
        raise RehearsalRefused("no real telescope: give --telescope NAME=... and --camera NAME=...")
    for name in sorted(set(tels) ^ set(cams)):
        raise RehearsalRefused(
            f"{name}: a real telescope needs both --telescope {name}=... and --camera {name}=..."
        )
    for extra in sorted((set(focs) | set(rots)) - set(tels)):
        raise RehearsalRefused(f"--focuser/--rotator {extra}: not a real telescope (--telescope)")
    sources: dict[str, str] = {}
    dispatch = calibration = requests = None
    if getattr(args, "dispatch", None):
        dispatch = load_dispatch(args.dispatch)
        sources["dispatch"] = str(args.dispatch)
    if getattr(args, "requests", None):
        requests = load_requests(args.requests)
        sources["requests"] = str(args.requests)
    elif dispatch is not None:
        # The dispatch plan's own requests (production's request file).
        own = dispatch.get("requests")
        if isinstance(own, str):
            requests = load_requests(own, "--dispatch's requests")
            sources["requests"] = own
        elif isinstance(own, list):
            requests = own
            sources["requests"] = f"{args.dispatch} (inline)"
        else:
            raise RehearsalRefused(f"--dispatch {args.dispatch}: no 'requests' (give --requests)")
    if getattr(args, "calibration", None):
        calibration = load_calibration(args.calibration)
        sources["calibration"] = str(args.calibration)
    duration = args.duration
    if duration is None and requests is None and calibration is None:
        duration = 2 * 3600.0  # the default of an invented rehearsal
    real = {}
    try:
        for name in tels:
            mount = Endpoint.parse(tels[name])
            rot = rots.get(name)
            real[name] = RealTelescope(
                telescope=mount,
                camera=Endpoint.parse(cams[name]),
                focuser=Endpoint.parse(focs[name]) if name in focs else mount,
                rotator=None if rot == "none" else (Endpoint.parse(rot) if rot else mount),
            )
        return RehearsalSettings(
            real=real,
            end_action=EndAction.parse(args.end_action),
            az_windows=_az_windows(args.az_window, real),
            duration=duration,
            exptime=args.exptime,
            images=args.images,
            image_exptime=args.image_exptime,
            spectra=args.spectra,
            ignore_twilight=args.ignore_twilight,
            console_port=None if args.console_port < 0 else args.console_port,
            kiwispec_url=getattr(args, "kiwispec", None),
            catalog_guide=_catalog_config(args),
            recovery=_recovery(getattr(args, "recovery", None) or [], real),
            site_config=getattr(args, "site_config", None),
            requests=requests,
            dispatch=dispatch,
            calibration=calibration,
            sources=sources,
        )
    except ValueError as exc:
        raise RehearsalRefused(str(exc)) from exc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Rehearse the MINERVA RV night in real time on real mounts and cameras"
        " with the enclosure CLOSED; everything else simulated (docs/demo.md).",
    )
    ap.add_argument("--out", required=True, help="directory for configs, logs, data and records")
    ap.add_argument(
        "--telescope",
        action="append",
        metavar="NAME=HOST:PORT/N",
        help="a real mount's Alpaca Telescope (its Focuser and Rotator: the same server and N"
        " unless --focuser/--rotator say otherwise); e.g. t1=127.0.0.1:11121/0. The night is"
        " exactly the telescopes given (any names; none is simulated)",
    )
    ap.add_argument(
        "--camera", action="append", metavar="NAME=HOST:PORT/N", help="its science camera"
    )
    ap.add_argument("--focuser", action="append", metavar="NAME=HOST:PORT/N", default=[])
    ap.add_argument(
        "--rotator",
        action="append",
        metavar="NAME=HOST:PORT/N|none",
        default=[],
        help="'none': no rotator",
    )
    ap.add_argument(
        "--i-know-the-enclosure-is-closed",
        action="store_true",
        help="required: the real enclosure is closed and stays closed (nothing here opens it)",
    )
    ap.add_argument(
        "--end-action",
        default="leave",
        help="each real mount at the end (also on Ctrl-C or an error): 'leave' (tracking off,"
        " where it is; default) or 'altaz:ALT,AZ' (tracking off, slew there)",
    )
    ap.add_argument(
        "--az-window",
        action="append",
        metavar="NAME=LO,HI",
        default=[],
        help="refuse a real mount's slews whose target azimuth is outside LO..HI deg",
    )
    ap.add_argument(
        "--duration",
        type=parse_duration,
        default=None,
        help="an upper bound on the night, e.g. 2h, 90m (default 2h; with --requests,"
        " --dispatch or --calibration none: the night ends at morning twilight)",
    )
    ap.add_argument(
        "--requests",
        metavar="FILE",
        help="observe these real request groups (requests.json, or what"
        " 'robofast.sites.minerva.target_sheet export' writes) with their own exposure times,"
        " instead of invented ones; lamp requests (ARC, LAMP_FLAT) are skipped and filters"
        " dropped (no filter wheel), each with a log line. A real night: see --calibration",
    )
    ap.add_argument(
        "--dispatch",
        metavar="FILE",
        help="production's dispatch plan entry (its limits, Sun, Moon, weights) instead of"
        " sites/minerva/dispatch.example.json; its own requests unless --requests is given."
        " Its state, ToO drop box and plan record are replaced by the rehearsal's own",
    )
    ap.add_argument(
        "--calibration",
        metavar="FILE",
        help="production's calibration plan, run as production does: in the evening if the"
        " Sun is above 0, then the night from Sun -6 to morning twilight, then in the morning"
        " if the Sun is above -12; biases and darks only (lamp, slit-flat LED frames and"
        " sequences are skipped with a log line); test frames",
    )
    ap.add_argument(
        "--exptime", type=float, default=60.0, help="spectrum exposure time, s (simulated)"
    )
    ap.add_argument(
        "--images", type=int, default=2, help="imaging requests per telescope (default 2)"
    )
    ap.add_argument(
        "--image-exptime", type=float, default=10.0, help="real camera exposure time, s"
    )
    ap.add_argument("--spectra", type=int, help="number of SPECTRUM requests (default: enough)")
    ap.add_argument(
        "--ignore-twilight",
        action="store_true",
        help=f"observe now even if the Sun is up (targets >= {MIN_SUN_SEP:g} deg from the Sun)",
    )
    ap.add_argument(
        "--console-port", type=int, default=0, help="observer console port (0 any, -1 none)"
    )
    ap.add_argument(
        "--kiwispec",
        metavar="URL",
        help="use this already-running KiwiSpec service (the REAL spectrograph) instead of the"
        " simulated one; only GET /status is checked first (never /restart_camera, /backlight)",
    )
    ap.add_argument(
        "--catalog-guide",
        action="store_true",
        help="the simulated FAU guide cameras show the real catalog star field around each"
        " target (fails at once if the catalog cannot answer)",
    )
    ap.add_argument(
        "--catalog-source",
        help="--catalog-guide's catalog: gaia (default), ucac4 or 2mass (robofast.catalog)",
    )
    ap.add_argument(
        "--catalog-dir",
        help="--catalog-guide's catalog cache directory (default $ROBOFAST_CATALOG_DIR, else"
        " ~/.cache/robofast/catalog)",
    )
    ap.add_argument(
        "--recovery",
        action="append",
        metavar="NAME=FILE",
        default=[],
        help="a real telescope's recovery policy: a JSON file in the sequencer's 'recovery'"
        " schema (docs/recovery.md); at the preflight a failing telescope gets it once and is"
        " dropped if it still fails, and in the night it is the sequencer's ladder",
    )
    ap.add_argument(
        "--site-config",
        metavar="FILE",
        default=None,
        help="the site's enclosure config, as production runs it (default"
        " sites/minerva/aqawan1.json): each real camera's 'cooling' entry there"
        " (telescopes.<name>.camera.cooling) keeps it cooled (docs/cooling.md), and it is"
        " the base of the rehearsal's enclosure config",
    )
    # Removed: refused with a pointer to the site config (settings_from_args).
    ap.add_argument("--cooling", action="append", default=[], help=argparse.SUPPRESS)
    ap.add_argument("--log-level", default="WARNING")
    args = ap.parse_args(argv)
    if isinstance(args.duration, str):
        args.duration = parse_duration(args.duration)
    logging.basicConfig(
        level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    try:
        settings = settings_from_args(args)
    except RehearsalRefused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    try:
        outcome = asyncio.run(rehearse(Path(args.out), settings))
    except RehearsalRefused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        # Before the night started (or after it): the end action has run.
        print("interrupted; see the end action above", file=sys.stderr)
        return 130
    print(summary(outcome))
    problems = check(outcome)
    for p in problems:
        print("PROBLEM:", p)
    print("OK: every check passed" if not problems else f"{len(problems)} problems")
    return 0 if not problems else 1


__all__ = [
    "EndAction",
    "RealTelescope",
    "Rehearsal",
    "RehearsalOutcome",
    "RehearsalRefused",
    "RehearsalSettings",
    "check",
    "main",
    "rehearse",
    "summary",
]

if __name__ == "__main__":
    sys.exit(main())
