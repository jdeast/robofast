"""The sequencer of one enclosure as its own process.

Running the sequencer
---------------------
::

    python -m robofast.sequencer_service --config aqawan1.json [--plan PLAN]

``--config`` is the enclosure's config file (:mod:`robofast.config`),
the same one its safety supervisor reads. The sequencer uses these parts of
it (``sites/minerva/aqawan1.json`` is a complete example)::

    {
      "name": "aqawan1",
      "listen": "127.0.0.1:8100",
      "telescopes": {
        "t1": {"telescope": "127.0.0.1:11120/0", "camera": "127.0.0.1:11130/0"},
        "t2": {"telescope": "127.0.0.1:11121/0", "camera": "127.0.0.1:11131/0",
               "filterwheel": "127.0.0.1:11131/0", "port_action": "..."}
      },
      "sequencer": {"error_backoff": 300, "max_consecutive_errors": 3,
                    "idle_release_after": 900},
      "plan": {"type": "calibration", "biases": 10, "darks": [[60, 5]]}
    }

and optionally:

* ``sequencer_name`` -- its lease holder name (default: ``name``). Keep it
  stable: a restarted sequencer recovers its predecessor's lease by it.
* ``supervisor_url`` -- the supervisor's API (default: ``http://`` +
  ``listen``).
* ``lease_client`` -- :class:`~robofast.lease_client.RemoteSupervisor`
  keyword arguments (``timeout``, ``poll``, ``retry``).
* ``command_timeout`` -- default per-command timeout for the telescopes and
  cameras (s; default 5).
* per telescope, ``filterwheel`` (an Alpaca FilterWheel; filters are
  selected by name from its ``Names``) and ``port_action`` (the telescope's
  Alpaca ``Action`` that selects an M3 port, given the port name as its
  parameter; without it, an observation that names a port fails rather than
  use the wrong one).
* per telescope, ``spectrum_port``: the M3 port (a ``port_action``
  parameter, e.g. ``"fau"``) every spectrum it leads or joins is taken
  through, selected before the slew (needs ``port_action``; without it the
  M3 stays where it is for spectra; robofast.sequencer, "Filters and M3
  ports").
* per telescope, ``fau_focus_model``: the FAU focus prediction's model
  (a :class:`~robofast.autofocus.FocusModel` ``terms``/``reference``;
  docs/autofocus.md, "Predicted FAU focus"); without it the prediction is
  the last accepted FAU measurement.
* per telescope, ``calstage``: the TRES front end's calibration stage (an
  Alpaca FilterWheel whose ``Names`` are its positions,
  ``docs/tres_frontend.md``); an observation's ``calstage`` is selected by
  name before its exposures.
* per telescope, ``lamps``: the spectrograph's calibration lamps
  (:class:`~robofast.lamps.LampSetup`: the lamp switch's address, each
  lamp's warm-up and calibration-stage position; docs/pulizzi.md), for
  ``ARC`` and ``LAMP_FLAT`` (``kind="arc"``/``"lamp_flat"``). Every cleanup
  switches the lamps off.
* per telescope, ``adc``: the atmospheric dispersion corrector's tracking
  switch (robofast's ADC server's Alpaca Switch, ``docs/adc.md``): tracking
  on and settled before light frames (a warning, not a failure, if it does
  not settle), off (prisms neutral) at every cleanup; its state goes in
  the FITS headers.
* per telescope, ``focuser`` and ``rotator`` (Alpaca devices, read for
  the FITS headers). With an ``autofocus`` entry
  (:class:`~robofast.autofocus.AutofocusSetup`; ``docs/autofocus.md``)
  the sequencer also moves the focuser, for ``kind="autofocus"``
  observations.
* ``autofocus_triggers`` -- insert autofocus observations into the plan
  (:class:`~robofast.autofocus_plan.AutofocusTriggers`): at the start
  of the night, on a temperature change, on FWHM degradation.
* per telescope, ``guider``: the guider service's URL, or ``{"url": ...,
  "acquire_timeout": s, "timeout": s, "poll_interval": s}``
  (:class:`~robofast.guider.service.GuiderRemote`; docs/guider.md).
  Observations with ``guide`` start it on target; cleanup stops it before
  parking.
* per telescope, ``pointing``: robofast's own pointing model
  (:class:`~robofast.pointmodel.PointingCorrector`;
  docs/pointing_model.md): applied to every slew, measured on every solved
  frame, built by ``kind="pointing_model"`` runs.
* per telescope, ``pa_calibration``: the port PA calibration store and the
  routine's settings (:class:`~robofast.rotcal.RotatorSetup`;
  docs/rotcal.md); the sequencer then also moves the rotator, for
  ``kind="rotator_calibration"``, and the frame pipeline seeds every
  frame's WCS from it.
* per telescope, ``recovery``: the recovery ladder per device
  (:class:`~robofast.recovery.RecoveryLadder`; docs/recovery.md):
  reconnect, restart the vendor software, home a PWI mount (telescope),
  power-cycle its PDU outlet, then give up for the night.
* per telescope, the camera's own ``cooling`` (``"camera": {"address":
  "host:port/N", "cooling": {...}}``; :func:`~robofast.config.camera_entry`):
  keep the camera cooled (:class:`~robofast.cooling.CoolingConfig`;
  docs/cooling.md): ``{"setpoint": C, "tolerance": C, "settle_timeout": s}``
  (``tolerance`` default 1, ``settle_timeout`` 900). robofast sets ``SetCCDTemperature``
  and ``CoolerOn`` whenever it connects or reconnects the camera (startup,
  every recovery rung), turns a cooler found off back on (an alarm), and
  lets light frames wait, bounded, for the CCD to settle (``COOLOK`` in
  the header). Without it robofast leaves the cooler alone.
* ``images`` -- save every frame (:mod:`robofast.imaging`;
  ``docs/data.md``): ``{"data_root": "/data", "site": "minerva", ...}``
  with :class:`~robofast.imaging.ImagingConfig` fields; a relative
  ``data_root`` is relative to the config file. The enclosure's ``site``
  gives the Sun and Moon and the night; ``devices.observingconditions``
  (the weather bridge, only read) the weather keywords; the supervisor's
  status the shutter. Without ``images`` no frame is saved.
* ``plugins`` -- plug-in modules to load first (docs/plugins.md): plan
  types, observation kinds, instrument types a site adds.
* ``spectrograph`` -- the enclosure's fiber-fed spectrograph:
  ``{"type": ..., "telescopes": {"t1": "T1", ...}, "data_root": ...,
  "instrument": ..., ...}``. ``type`` (required) is its instrument type
  (:mod:`robofast.instruments`), which builds its client from the
  rest of the entry: ``"kiwispec"``
  (:class:`~robofast.devices.kiwispec_service.KiwiSpecRemote`;
  ``docs/kiwispec.md``, ``docs/rv_night.md``) takes ``"url"``,
  ``"timeout"``, ``"abort_timeout"``, ``"refresh_timeout"`` (a status read
  fresh) and ``"queue_wait"`` (s). ``restart`` (any type; optional):
  the restart rung for the spectrograph PC's server,
  ``{"command": [...], "timeout": 300, "settle": 10, "max_restarts": 1,
  "min_interval": 1800}`` (:class:`~robofast.sequencer.SpectrographRestart`;
  docs/kiwispec.md, "Restarting the spectrograph PC's server").
  ``instrument``, the sidecars' instrument name, is required with a data
  root. ``queue_wait`` (default ``sequencer.spectrograph_queue_wait``) is how
  long a request waits in the service's queue while another enclosure
  holds the shared spectrograph (docs/kiwispec.md). ``telescopes`` maps the
  enclosure's telescope names to the spectrograph service's (default: the
  same). Spectrum and spectrograph calibration sidecars go under
  ``data_root`` (default: ``images.data_root``; relative to the config
  file), with the barycentric correction for the enclosure's ``site``.
  Observations of kind ``spectrum`` need it (the dispatch scheduler's
  ``SPECTRUM`` configurations), as do a calibration plan's ``spectrograph``
  frames.
* ``sequences`` -- config-defined sequences (docs/sequences.md): named
  step lists (the calibration stage, lamps, waits, frames, ...), each
  checked here against the telescopes it may run on, run by observations
  of kind ``sequence`` (a static plan's targets, a calibration plan's
  ``sequences``).
* ``operator_control`` -- a directory: the observer console's pause,
  resume and stop commands come in through it
  (:class:`~robofast.console.hold.OperatorHold`, which wraps the plan;
  ``docs/console.md``). Relative to the config file.
* ``clock`` -- simulation only: the clock every night name and time stamp
  comes from (:func:`robofast.clock.clock_from_config`; e.g.
  ``{"file": "clock.json"}``). Default: the host's clock (which must be
  NTP-disciplined, docs/deploy.md).
* ``status_file`` -- write a status snapshot (:func:`snapshot`) to this
  JSON file every ``status_interval`` seconds (default 5), atomically. The
  request API (:mod:`robofast.request_api`) reads it; a snapshot older
  than its ``max_age`` means the sequencer is not running.
* ``night_state`` -- the night's decisions, kept across the night's runs
  (the evening calibrations, the night, a restart, the morning
  calibrations; :mod:`robofast.night_state`): telescopes that gave up,
  cameras disabled, the recovery ladders' power cycles, incidents.
  Relative to the config file. Default: ``<sequencer name>-night-state.json``
  next to ``status_file`` (none without one); ``false``: each run keeps
  its own (as before 2026-11-30).
* ``acquisition_samples`` -- a directory for the guider acquisitions'
  pointing samples (docs/pointing_model.md, "Acquisition samples") of
  telescopes with no ``pointing`` store (those go to the store's
  ``samples``): ``<dir>/<telescope>/<port>/samples.jsonl``. Relative to
  the config file. Default: ``pointing-samples`` next to ``status_file``
  (none without one); ``false``: not kept.

``sequencer`` holds :class:`~robofast.sequencer.SequencerConfig` fields.
``plan`` is a plan entry (:func:`robofast.plan.plan_from_config`): the
dispatch scheduler (``{"type": "dispatch", ...}``, see
:func:`robofast.dispatch.dispatch_from_config`;
``sites/minerva/dispatch.example.json``), a static target list or a
calibration-only plan. ``--plan FILE`` replaces it with the entry in FILE,
or, if FILE holds a JSON list, with a static plan of those targets. A plan
with a background task (the dispatch scheduler's ToO drop box) runs it
alongside the sequencer.

Signals and exit status
-----------------------
SIGTERM or SIGINT stops it cleanly: the observations are cancelled, every
exposure aborted and every telescope parked, and the lease released. It also
exits when the plan has nothing more for any telescope: the dispatch
scheduler's night ends at dawn, a calibration plan's once its frames are
taken (with the enclosure closed). ``deploy/robofast-sequencer@.service``
and its timer start it each afternoon: evening calibrations, a wait for the
Sun (:mod:`robofast.when`), the night, morning calibrations. Exit
status:

* 0 -- stopped by a signal, or the plan is done;
* 2 -- bad command line or config;
* 3 -- needs an operator: quarantined, or a telescope still sits out (or
  gave up) when the run ends.
  The process manager must not restart it (``RestartPreventExitStatus`` in
  ``deploy/robofast-sequencer@.service``).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from robofast.adc import ADCSwitches, adc_entry
from robofast.alpaca import alpaca_owner
from robofast.autofocus import AutofocusSetup
from robofast.autofocus_plan import AutofocusTriggers, TriggerConfig
from robofast.cancel import stop_tasks
from robofast.clock import (
    Clock,
    NightRule,
    clock_from_config,
    moved_to_site,
    plan_with_night_rule,
)
from robofast.config import (
    altitude_limits,
    camera_entry,
    device_address,
    load_config,
    require_keys,
    telescopes,
)
from robofast.imaging import imaging_from_config
from robofast.instruments import INSTRUMENT_TYPES
from robofast.lease_client import RemoteSupervisor
from robofast.owner import DeviceOwner
from robofast.plan import CalibrationPlan, PlanProvider, StaticPlan, plan_from_config
from robofast.plugins import load_config_plugins
from robofast.sequencer import Sequencer, SequencerConfig, SpectrographRestart, TelescopeUnit
from robofast.sequences import check_request_sequences, sequences_from_config
from robofast.spectra import SpectrumRecorder
from robofast.timeline import Timeline

log = logging.getLogger(__name__)

#: Exit status for "do not restart me; an operator must look".
NEEDS_OPERATOR = 3


TELESCOPE_KEYS = {
    "telescope",
    "camera",
    "filterwheel",
    "calstage",
    "port_action",
    "spectrum_port",
    "focuser",
    "rotator",
    "autofocus",
    "fau_focus_model",
    "guider",
    "pointing",
    "pa_calibration",
    "recovery",
    "sky_flats",
    "lamps",
    "adc",
    "limits",
}


def build_units(
    config: dict[str, Any],
    timeline: Timeline,
    command_timeout: float,
    *,
    imagebytes: bool = True,
    aux: dict[str, dict[str, DeviceOwner]] | None = None,
    base: Path | None = None,
) -> list[TelescopeUnit]:
    """One :class:`TelescopeUnit` per entry of ``telescopes``. Focusers and
    rotators (read for headers) go into ``aux["focuser"]`` and
    ``aux["rotator"]`` by telescope name, if ``aux`` is given; a telescope
    with an ``autofocus`` entry also lets the sequencer move its focuser."""
    units = []
    adc_switches: dict[str, ADCSwitches] = {}
    for name, entry in telescopes(config).items():
        if "camera" not in entry:
            raise ValueError(f"telescope {name!r} has no camera")
        camera_address, cooling_entry = camera_entry(name, entry)
        unknown = set(entry) - TELESCOPE_KEYS
        if unknown:
            raise ValueError(f"telescope {name!r}: unknown keys {sorted(unknown)}")
        altitude_limits(name, entry)  # validated here; the console uses them
        owners: dict[str, Any] = {}
        for kind in (
            "telescope",
            "camera",
            "filterwheel",
            "calstage",
            "focuser",
            "rotator",
            "adc",
        ):
            if kind not in entry:
                continue
            spec = camera_address if kind == "camera" else entry[kind]
            if kind == "adc":
                spec, adc_switches[name] = adc_entry(spec, f"telescope {name!r}: adc")
            address, number = device_address(spec)
            owners[kind] = alpaca_owner(
                f"{name}.{kind}",
                {"calstage": "filterwheel", "adc": "switch"}.get(kind, kind),
                address,
                timeline,
                number=number,
                default_timeout=command_timeout,
                imagebytes=imagebytes,
            )
            if kind in ("focuser", "rotator", "adc") and aux is not None:
                aux.setdefault(kind, {})[name] = owners[kind]
        port_action = entry.get("port_action")
        if port_action is not None and (not isinstance(port_action, str) or not port_action):
            raise ValueError(f"telescope {name!r}: port_action must be a non-empty string")
        spectrum_port = entry.get("spectrum_port")
        if spectrum_port is not None:
            if not isinstance(spectrum_port, str) or not spectrum_port:
                raise ValueError(f"telescope {name!r}: spectrum_port must be a non-empty string")
            if port_action is None:
                raise ValueError(
                    f"telescope {name!r}: spectrum_port {spectrum_port!r} needs a port_action"
                    " (the Action that selects an M3 port)"
                )
        autofocus = None
        if entry.get("autofocus") is not None:
            if "focuser" not in owners:
                raise ValueError(f"telescope {name!r}: autofocus needs a focuser")
            try:
                autofocus = AutofocusSetup.from_dict(entry["autofocus"], base)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"telescope {name!r}: {exc}") from exc
        fau_focus_model = None
        if entry.get("fau_focus_model") is not None:
            from robofast.autofocus import FocusModel

            try:
                fau_focus_model = FocusModel.from_dict(entry["fau_focus_model"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"telescope {name!r}: fau_focus_model: {exc}") from exc
        pointing = None
        if entry.get("pointing") is not None:
            from robofast.pointmodel import PointingCorrector

            try:
                pointing = PointingCorrector.from_config(name, entry["pointing"], base=base)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"telescope {name!r}: {exc}") from exc
        pa_cal = None
        if entry.get("pa_calibration") is not None:
            from robofast.rotcal import RotatorSetup

            try:
                pa_cal = RotatorSetup.from_config(entry["pa_calibration"], base=base)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"telescope {name!r}: {exc}") from exc
        lamp_setup = lamps_owner = None
        if entry.get("lamps") is not None:
            from robofast.lamps import LampSetup

            try:
                lamp_setup = LampSetup.from_dict(entry["lamps"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"telescope {name!r}: {exc}") from exc
            address, number = device_address(lamp_setup.switch)
            lamps_owner = alpaca_owner(
                f"{name}.lamps",
                "switch",
                address,
                timeline,
                number=number,
                default_timeout=command_timeout,
                imagebytes=imagebytes,
            )
        recovery = None
        if entry.get("recovery") is not None:
            from robofast.recovery import RecoveryLadder

            try:
                recovery = RecoveryLadder.from_config(name, entry["recovery"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"telescope {name!r}: {exc}") from exc
        cooling = None
        if cooling_entry is not None:
            from robofast.cooling import CameraCooling, CoolingConfig

            try:
                cooling = CameraCooling(name, CoolingConfig.from_dict(cooling_entry))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"telescope {name!r}: camera.{exc}") from exc
        guider = None
        if "guider" in entry:
            from robofast.guider.service import GuiderRemote

            g = entry["guider"]
            g = {"url": g} if isinstance(g, str) else dict(g)
            guider = GuiderRemote(g.pop("url"), scope=name, **g)
        units.append(
            TelescopeUnit(
                name,
                owners["telescope"],
                owners["camera"],
                filterwheel=owners.get("filterwheel"),
                calstage=owners.get("calstage"),
                adc=owners.get("adc"),
                adc_switches=adc_switches.get(name) or ADCSwitches(),
                lamps=lamps_owner,
                lamp_setup=lamp_setup,
                port_action=port_action,
                spectrum_port=spectrum_port,
                focuser=owners.get("focuser") if autofocus is not None else None,
                autofocus=autofocus,
                guider=guider,
                fau_focus_model=fau_focus_model,
                pointing=pointing,
                rotator=owners.get("rotator") if pa_cal is not None else None,
                pa_calibration=pa_cal,
                recovery=recovery,
                flats=_flats(name, entry.get("sky_flats")),
                cooling=cooling,
            )
        )
    if not units:
        raise ValueError("the config lists no telescopes")
    return units


def _flats(name: str, d: Any) -> Any:
    if d is None:
        return None
    from robofast.skyflats import FlatConfig

    try:
        return FlatConfig.from_dict(d)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"telescope {name!r}: {exc}") from exc


def load_plan(path: str | Path, names: list[str]) -> PlanProvider:
    """A plan entry from a JSON file, or a static plan from a JSON list."""
    path = Path(path)
    data = json.loads(path.read_text())
    if isinstance(data, list):
        return StaticPlan(data, names)
    return plan_from_config(data, names, base=path.parent)


def acquisition_samples_path(config: dict[str, Any], base: Path | None = None) -> Path | None:
    """Where acquisition samples go (module doc, ``acquisition_samples``)."""
    entry = config.get("acquisition_samples")
    if entry is False:
        return None
    if entry is None:
        status = config.get("status_file")
        if not status:
            return None
        path = Path(status).with_name("pointing-samples")
    elif isinstance(entry, str) and entry:
        path = Path(entry)
    else:
        raise ValueError(f"acquisition_samples: a directory or false, not {entry!r}")
    if base is not None and not path.is_absolute():
        path = base / path
    return path


def night_state_path(config: dict[str, Any], base: Path | None = None) -> Path | None:
    """The night state file (module doc, ``night_state``): the config's,
    else ``<sequencer name>-night-state.json`` next to the ``status_file``;
    None (``"night_state": false``, or neither): each run keeps its own."""
    entry = config.get("night_state")
    if entry is False:
        return None
    if entry is None:
        status = config.get("status_file")
        if not status:
            return None
        name = config.get("sequencer_name") or config.get("name") or "sequencer"
        path = Path(status).with_name(f"{name}-night-state.json")
    elif isinstance(entry, str) and entry:
        path = Path(entry)
    else:
        raise ValueError(f"night_state: a file name or false, not {entry!r}")
    if base is not None and not path.is_absolute():
        path = base / path
    return path


def build(
    config: dict[str, Any],
    timeline: Timeline,
    *,
    plan: PlanProvider | None = None,
    base: Path | None = None,
    clock: Clock | None = None,
) -> tuple[Sequencer, RemoteSupervisor]:
    """A sequencer wired to the devices and the supervisor in ``config``
    (and, with an ``images`` entry, its frame pipeline: ``seq.imaging``).
    ``clock`` (else the config's ``clock``, else a given plan's, else the
    host's) is the one clock of :mod:`robofast.clock`."""
    load_config_plugins(config)
    if clock is None and config.get("clock") is not None:
        clock = clock_from_config(config["clock"], base)
    command_timeout = float(config.get("command_timeout", 5.0))
    images = config.get("images") or {}
    moved_to_site(images, "images")
    # The one night rule (robofast.clock): the site's.
    night_rule = NightRule.from_site(config.get("site"))
    aux: dict[str, dict[str, DeviceOwner]] = {}
    units = build_units(
        config,
        timeline,
        command_timeout,
        imagebytes=bool(images.get("imagebytes", True)),
        aux=aux,
        base=base,
    )
    names = [u.name for u in units]
    sequences = sequences_from_config(config)
    if plan is None:
        if "plan" not in config:
            raise ValueError("no plan: give the config a 'plan' entry or use --plan")
        plan = plan_from_config(
            plan_with_night_rule(config["plan"], config.get("site")), names, base=base, clock=clock
        )
    record_rule = getattr(getattr(plan, "record", None), "rule", None)
    if isinstance(record_rule, NightRule) and isinstance(config.get("site"), dict):
        if record_rule != night_rule:
            raise ValueError(
                f"the plan record names nights by {record_rule}, the frames and spectra by"
                f" {night_rule}: give both sites the same 'timezone' and 'night_rollover_hour'"
                " (robofast/clock.py)"
            )
    check_plan_sequences(plan, sequences)
    triggers = None
    if config.get("autofocus_triggers") is not None:
        focusable = [u.name for u in units if u.autofocus is not None]
        if not focusable:
            raise ValueError("autofocus_triggers: no telescope has an autofocus entry")
        tcfg = TriggerConfig.from_dict(config["autofocus_triggers"])
        plan = triggers = AutofocusTriggers(plan, tcfg, telescopes=focusable)
    if config.get("operator_control") is not None:
        # The observer console's pause/resume/stop (docs/console.md).
        from robofast.console.hold import OperatorHold

        control = Path(config["operator_control"])
        if base is not None and not control.is_absolute():
            control = base / control
        plan = OperatorHold(plan, names, control)
    url = config.get("supervisor_url") or f"http://{config.get('listen', '127.0.0.1:8100')}"
    remote = RemoteSupervisor(url, **config.get("lease_client", {}))
    weather = None
    oc = (config.get("devices") or {}).get("observingconditions")
    if config.get("images") is not None and oc:
        address, number = device_address(oc)
        weather = alpaca_owner(
            "telemetry.observingconditions",
            "observingconditions",
            address,
            timeline,
            number=number,
            default_timeout=command_timeout,
        )
    imaging = imaging_from_config(
        config,
        timeline,
        supervisor=remote,
        weather=weather,
        focusers=aux.get("focuser"),
        rotators=aux.get("rotator"),
        adcs=aux.get("adc"),
        adc_switches={u.name: u.adc_switches for u in units if u.adc is not None},
        base=base,
    )
    if imaging is not None:
        for u in units:
            if u.guider is not None and getattr(u.guider, "registry", 0) is None:
                u.guider.registry = imaging.registry  # guide values in the headers
        imaging.owners = [o for d in aux.values() for o in d.values()]
        if weather is not None:
            imaging.owners.append(weather)
    seq_config = SequencerConfig(**config.get("sequencer", {}))
    spectrograph, spec_names, spectra = spectrograph_from_config(
        config, base, queue_wait=seq_config.spectrograph_queue_wait
    )
    seq = Sequencer(
        config.get("sequencer_name") or config["name"],
        supervisor=remote,
        telescopes=units,
        plan=plan,
        timeline=timeline,
        config=seq_config,
        imaging=imaging,
        spectrograph=spectrograph,
        spectrograph_names=spec_names,
        spectra=spectra,
        clock=clock,
        sequences=sequences,
        night_rule=night_rule,
        night_state=night_state_path(config, base),
        spectrograph_restart=spectrograph_restart_from_config(config),
        acquisition_samples=acquisition_samples_path(config, base),
    )
    if triggers is not None:
        triggers.bind(seq.registry)
    bind_values = getattr(plan, "bind_values", None)
    if callable(bind_values) and bind_values(seq.registry):
        # The plan's seeing source collects the guiders' FWHM from the
        # registry (docs/seeing.md): every guider publishes there, with or
        # without a frame pipeline.
        for u in units:
            if u.guider is not None and getattr(u.guider, "registry", 0) is None:
                u.guider.registry = seq.registry
    return seq, remote


def check_plan_sequences(plan: PlanProvider, sequences: dict[str, Any]) -> None:
    """A static or calibration plan's sequence observations name sequences
    of the config, for telescopes they run on; a calibration plan's are dark
    (it never opens the enclosure). Other plans are checked as they run."""
    limits = getattr(plan, "limits", None)
    if isinstance(limits, dict) and isinstance(getattr(plan, "sequences", None), dict):
        # A dispatch plan: the sequences its requests may name.
        plan.sequences = check_request_sequences(limits, sequences)
    queues = getattr(plan, "queues", None)
    if not isinstance(queues, dict):
        return
    calibration = isinstance(plan, CalibrationPlan)
    for tel, queue in queues.items():
        for obs in queue:
            if obs.kind != "sequence":
                continue
            seq = sequences.get(obs.sequence or "")
            what = f"plan: {obs.name!r} on {tel}"
            if seq is None:
                raise ValueError(
                    f"{what}: no sequence {obs.sequence!r} in the config's sequences"
                    f" ({sorted(sequences) or 'none'})"
                )
            if not seq.runs_on(tel):
                raise ValueError(f"{what}: sequence {seq.name} is for {list(seq.telescopes or ())}")
            if obs.sequence_params:
                if seq.rebuild is None:
                    raise ValueError(
                        f"{what}: sequence {seq.name} is not made from a template, so it takes"
                        " no sequence_params"
                    )
                try:
                    seq = seq.rebuild(dict(obs.sequence_params))
                except ValueError as exc:
                    raise ValueError(f"{what}: sequence_params: {exc}") from None
            if calibration and seq.light:
                raise ValueError(
                    f"{what}: sequence {seq.name} takes sky light; a calibration plan never opens"
                )


#: A ``spectrograph`` entry's keys for any type (its type's client takes
#: the rest: :attr:`~robofast.instruments.InstrumentType.client_keys`).
SPECTROGRAPH_KEYS = {"type", "telescopes", "data_root", "instrument", "restart"}


def spectrograph_from_config(
    config: dict[str, Any], base: Path | None = None, *, queue_wait: float = 600.0
) -> tuple[Any, dict[str, str], SpectrumRecorder | None]:
    """The ``spectrograph`` entry (module doc): its client, the telescope
    name map, and the sidecar writer (None without a data root)."""
    entry = config.get("spectrograph")
    if entry is None:
        return None, {}, None
    if not isinstance(entry, dict):
        raise ValueError("spectrograph: expected {'type': ..., ...} (module doc)")
    entry = {k: v for k, v in entry.items() if not k.startswith("_")}
    require_keys(entry, ("type",), "spectrograph (its instrument type)")
    itype = INSTRUMENT_TYPES.lookup(entry["type"], "spectrograph.type")
    unknown = set(entry) - SPECTROGRAPH_KEYS - itype.client_keys
    if unknown:
        raise ValueError(f"spectrograph: unknown keys {sorted(unknown)}")
    from robofast.sky import Site  # imports astropy

    remote = itype.client(
        {k: v for k, v in entry.items() if k in itype.client_keys},
        name=str(config.get("sequencer_name") or config.get("name") or ""),
        queue_wait=queue_wait,
    )
    names = {str(k): str(v) for k, v in (entry.get("telescopes") or {}).items()}
    unknown_tels = set(names) - set(telescopes(config))
    if unknown_tels:
        raise ValueError(f"spectrograph.telescopes: unknown telescopes {sorted(unknown_tels)}")
    root = entry.get("data_root") or (config.get("images") or {}).get("data_root")
    recorder = None
    if root is not None:
        site = config.get("site")
        if not isinstance(site, dict):
            raise ValueError("spectrograph: the barycentric correction needs the config's 'site'")
        require_keys(entry, ("instrument",), "spectrograph (sidecars are filed by instrument)")
        path = Path(root)
        if base is not None and not path.is_absolute():
            path = base / path
        images = config.get("images") or {}
        recorder = SpectrumRecorder(
            path,
            str(images.get("site", config.get("name", "site"))),
            Site(float(site["latitude"]), float(site["longitude"]), float(site["elevation"])),
            instrument=str(entry["instrument"]),
            rule=NightRule.from_site(site),
        )
    return remote, names, recorder


def spectrograph_restart_from_config(config: dict[str, Any]) -> SpectrographRestart | None:
    """The ``spectrograph`` entry's ``restart`` (module doc), or None."""
    entry = config.get("spectrograph")
    if not isinstance(entry, dict) or entry.get("restart") is None:
        return None
    return SpectrographRestart.from_dict(entry["restart"])


#: Timeline entries in each status snapshot.
TIMELINE_IN_SNAPSHOT = 100


def snapshot(seq: Sequencer, interval: float = 5.0) -> dict[str, Any]:
    """The sequencer's state for status pages: per telescope ``state``
    (``observing``, ``idle``, ``backoff``, ``escalated``, ``sitting_out``, ``gave_up``,
    ``finished`` or
    ``waiting`` -- for the enclosure to open), whether it is exposing, and
    what it is observing (from a plan with ``current()``, the dispatch
    scheduler). Stamped with the time and a ``max_age`` (design.md 3.8)."""
    current_fn = getattr(seq.plan, "current", None)
    try:
        current = current_fn() if current_fn is not None else {}
    except Exception:
        log.exception("plan.current()")
        current = {}
    now = time.monotonic()
    tels = {}
    for name, u in seq.units.items():
        if u.gave_up:
            state = "gave_up"
        elif u.escalation is not None:
            state = "escalated"  # an agent is at work on it (docs/recovery.md)
        elif u.finished:
            state = "finished"
        elif u.sitting_out is not None:
            state = "sitting_out"  # out until its check passes or it is readmitted
        elif u.retry_at > now:
            state = "backoff"
        elif u.idle:
            state = "idle"
        elif name in current or u.exposing:
            state = "observing"
        else:
            state = "waiting"
        tels[name] = {
            "state": state,
            "spectrum": u.spectrum,
            "exposing": u.exposing,
            "consecutive_errors": u.consecutive_errors,
            # Why it sits out (None: it does not), and whether only an
            # agent's retry or an operator's readmit lets it back
            # (docs/recovery.md, "When recovery fails").
            "sitting_out": u.sitting_out,
            "readmit_required": u.readmit_required,
            "current": current.get(name),
            "park_requested": u.park_requested,
            # Why its camera is disabled for the night (None: it is not).
            "camera_disabled": u.camera_disabled,
            # Automatic rotator homing: disabled (reason, alarm, since) until
            # an operator re-enables it, a home in progress or unverified.
            "rotator_home": (
                seq.rotator_home_guard.state(name) if seq.rotator_home_guard is not None else None
            ),
            "alarms": list(u.alarms),
            # Finished incidents, each with its one summary for a person.
            "incidents": [i.as_dict() for i in u.incidents if i.finished],
        }
    out = {
        "time": datetime.now(UTC).isoformat(),
        "max_age": 3 * interval,
        "sequencer": seq.name,
        "generation": seq.generation,
        "quarantined": seq.quarantined,
        "needs_operator": seq.needs_operator,
        # The enclosure's operating mode as the sequencer last read it.
        "mode": seq.modes.mode,
        "observe": seq.modes.observe,
        # A site that runs unattended with no hardware watchdog (docs/modes.md).
        "unwatched": seq.modes.unwatched,
        "telescopes": tels,
        # The latest of the sequencer's own timeline (the console's log).
        "timeline": seq.timeline.recent(TIMELINE_IN_SNAPSHOT, skip_sent=True),
    }
    if seq.spectrograph is not None:
        out["spectrograph"] = {
            "down": seq.spectrograph_down,
            "failures": seq.spectrograph_failures,
        }
        if seq.spectrograph_restart is not None:
            out["spectrograph"]["restarts"] = len(seq.spectrograph_restarts)
            out["spectrograph"]["max_restarts"] = seq.spectrograph_restart.max_restarts
    if seq.imaging is not None:
        # The value registry (design.md 3.8), and frames lost per telescope.
        out["values"] = seq.imaging.registry.as_json()
        for name in tels:
            failed = seq.imaging.failed(name)
            if failed:
                tels[name]["frames_failed"] = failed
    return out


def write_snapshot(seq: Sequencer, path: Path, interval: float = 5.0) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(snapshot(seq, interval), default=str))
        os.replace(tmp, path)
    except OSError:
        log.exception("could not write the status snapshot %s", path)


#: How long stopping waits for a background task (the plan's, telemetry's,
#: the status snapshot's) to end once cancelled.
STOP_TIMEOUT = 10.0


async def _publish(seq: Sequencer, path: Path, interval: float) -> None:
    while True:
        write_snapshot(seq, path, interval)
        await asyncio.sleep(interval)


async def run(
    seq: Sequencer,
    remote: RemoteSupervisor,
    *,
    status_file: str | Path | None = None,
    status_interval: float = 5.0,
    handle_signals: bool = True,
) -> None:
    """Run until the plan is done, an operator is needed, or a signal
    (``handle_signals`` false: the caller handles them, and cancels this
    task to stop it; :mod:`robofast.first_light`)."""
    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT) if handle_signals else ():
        # Windows' loops have none: Ctrl-C reaches asyncio.run, which cancels.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, task.cancel)
    # A plan's background task (the dispatch scheduler's ToO intake), if any.
    serve = getattr(seq.plan, "serve", None)
    background = [asyncio.create_task(serve(), name="plan-serve")] if serve else []
    if seq.imaging is not None:
        background.append(asyncio.create_task(seq.imaging.telemetry.run(), name="telemetry"))
    if seq.config.pwi_status_interval > 0:
        # Each telescope's PWI status between events (robofast.sequencer,
        # "Telemetry between events").
        background.append(asyncio.create_task(seq.publish_pwi_status(), name="pwi-telemetry"))
    if status_file is not None:
        background.append(
            asyncio.create_task(
                _publish(seq, Path(status_file), status_interval), name="status-snapshot"
            )
        )
    try:
        await seq.run()
    except asyncio.CancelledError:
        pass  # a signal: run() cleaned up and released the lease on its way out
    finally:
        await stop_tasks(background, STOP_TIMEOUT)  # bounded (robofast.cancel)
        if seq.imaging is not None:
            await seq.imaging.aclose()  # the frames still queued are written
            for owner in seq.imaging.owners:
                owner.close()
        if status_file is not None:
            write_snapshot(seq, Path(status_file), status_interval)  # the final state
        await remote.aclose()
        for unit in seq.units.values():
            for owner in (
                unit.telescope,
                unit.camera,
                unit.filterwheel,
                unit.calstage,
                unit.lamps,
                unit.adc,
            ):
                if owner is not None:
                    owner.close()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", required=True, help="enclosure config file (see module doc)")
    ap.add_argument("--plan", help="plan file, replacing the config's 'plan' entry")
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    try:
        config = load_config(args.config)
        load_config_plugins(config)  # before --plan, whose types may be a plug-in's
        tl = Timeline(maxlen=config.get("timeline_size", 10000))
        plan = None
        if args.plan:
            try:
                plan = load_plan(args.plan, list(telescopes(config)))
            except (OSError, ValueError, TypeError, KeyError) as exc:
                ap.error(f"{args.plan}: {exc!r}")
        seq, remote = build(config, tl, plan=plan, base=Path(args.config).parent)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        ap.error(f"{args.config}: {exc!r}")
    status_file = config.get("status_file")
    if status_file is not None:
        status_file = Path(args.config).parent / status_file
    asyncio.run(
        run(
            seq,
            remote,
            status_file=status_file,
            status_interval=float(config.get("status_interval", 5.0)),
        )
    )
    if seq.needs_operator:
        log.critical(
            "%s: needs an operator (quarantined=%s, gave up: %s, sitting out: %s,"
            " camera disabled: %s)",
            seq.name,
            seq.quarantined,
            [u.name for u in seq.units.values() if u.gave_up],
            [u.name for u in seq.units.values() if u.sitting_out is not None],
            [u.name for u in seq.units.values() if u.camera_disabled is not None],
        )
        sys.exit(NEEDS_OPERATOR)


if __name__ == "__main__":
    main()
