# RV spectra in the sequencer

How robofast takes a fiber-fed spectrum (KiwiSpec) with one or more
telescopes, from the request to the sidecar file. The spectrograph service
itself is in `docs/kiwispec.md`; running a whole simulated night is in
`docs/demo.md`.

## 1. Requests: the `SPECTRUM` configuration

A configuration of type `SPECTRUM` (`robofast/request_model.py`) is
one target observed with the enclosure's spectrograph:

```json
{"id": "HD10700-spec", "type": "SPECTRUM", "instrument_type": "spectrograph",
 "target": {"type": "ICRS", "name": "HD 10700", "ra": 26.017005, "dec": -15.937478,
            "proper_motion_ra": -1729.7, "proper_motion_dec": 855.3, "epoch": 2000.0,
            "parallax": 273.8},
 "instrument_configs": [{"exposure_time": 300, "exposure_count": 3,
                         "extra_params": {"iodine": true, "target_counts": 2e6}}]}
```

(The OCS request language, `docs/request_language.md`; `ra` and `dec` in
degrees.)

* Its `instrument_type` names an instrument whose type takes `SPECTRUM`:
  MINERVA's dispatch config declares its `spectrograph` as a `kiwispec`
  (`"instruments": {"spectrograph": {"type": "kiwispec"}}`;
  `robofast/instruments.py`, docs/plugins.md). Without an
  `instrument_type`, whichever of a telescope's instruments takes it. The
  telescopes that may feed it are the request's (`location.telescope`, or
  several in `extra_params.telescopes`), or every telescope with such an
  instrument.
* It is always guided (`guiding_config.mode` `ON`; `OFF` is refused). Its
  instrument configs are light, with no `filter` or `port`. The M3 port a
  spectrum uses is the telescope's, not the request's: with
  `"spectrum_port": "fau"` (and a `port_action`) in the enclosure config's
  telescope entry, every spectrum the telescope leads or joins selects that
  port before its slew, so an imaging visit that left the M3 on the imager
  port does not leave the next spectrum without its guide camera and fiber
  (MINERVA's FAU port; mixed imaging and spectra on one telescope, on-sky
  prep 2026-12-06). Without it the M3 stays where it is. KiwiSpec's own
  `extra_params` (declared by its instrument type,
  `robofast/devices/kiwispec_instrument.py`): `iodine` (true/false;
  absent: the spectrograph service's default) and `target_counts`
  (termination on the spectrograph's flux record -- at MINERVA the summed
  FAU guide-frame counts, a relative scale -- `exposure_time` then being
  the maximum),
  only for `SPECTRUM` and only on an instrument whose type declares them.
  The scheduler passes them to the observation as `spectrum["params"]`, as
  the spectrograph takes them (`iodine`: `"in"`/`"out"`), and the
  sequencer sends them with each frame.
* The target's `proper_motion_ra` (mu_alpha cos(dec)) and
  `proper_motion_dec` (mas/yr), `epoch` (Julian year, default 2000),
  `parallax` (mas) and `extra_params.radial_velocity` (km/s) are optional.
  The scheduler ignores them; the barycentric correction uses the proper
  motion.
* `from_legacy_csv` (`robofast.sites.minerva.legacy_csv`; the
  dispatch plan's `imports`, type `minerva.legacy_csv`) makes `SPECTRUM` configurations, and
  `sites/minerva/requests.example.json` uses them.

## 2. Dispatch: the leader and its feed

The telescope that picks a `SPECTRUM` request *leads* it. Its observation
(`kind="spectrum"`) names a `feed`: the leader, plus every other telescope
that the request allows, that is free (not in a visit of its own) and that
passes the hard constraints for the request now. Each of those is reserved:
when it next asks, it gets the same spectrum as a *member*
(`spectrum["leader"]` names the leader). An idle member is woken through
the sequencer's `preempt` with policy `next`, which interrupts nothing.

* Only the leader's report changes the request's status. A member's report
  only ends its reservation, and the leader's report ends all of them.
* One spectrum at a time: while one telescope's visit is a `SPECTRUM`, no
  other telescope may start another (`spectrograph in use by t1`).
* A busy telescope is not waited for. If T1 is imaging when T2 picks an RV
  target, T2 leads it alone.
* **A held telescope is not reserved.** The observer console's pause, stop
  or park (an operator hold, `docs/console.md`) reaches the scheduler
  (`set_held`, through the `OperatorHold` plan wrapper): a held telescope
  is never put in a feed, and a reservation it already has is dropped when
  the hold arrives. In the sequencer, a leader stops waiting for a member
  as soon as that member is held (`spectrum_member_held`) instead of
  waiting out `spectrum_ready_timeout`.
* **No spectra while the spectrograph is down** (section 3, "Spectrograph
  health"): every `SPECTRUM` configuration is rejected (`spectrograph down
  (...)`), imaging requests go on, and spectra are scheduled again once it
  is back.
* The plan record has `join` entries (a member given the spectrum),
  `member_outcome` entries, `held` (the telescopes under a hold) and
  `spectrograph` (down or back) entries, and its snapshots keep both;
  `python -m robofast.plan_record FILE --replay` replays them.

## 3. The sequencer

Each telescope of the feed, in its own task: slew, locate the fiber with
the backlight (`locate_fiber`; one telescope at a time, since the backlight
lights the whole bundle; on failure it guides on the configured fiber
position, as legacy did), and start guiding. While it guides, its guider
reports the counts inside the fiber's footprint on every frame to the
spectrograph service (`flux_report`; `docs/kiwispec.md`, "Flux from the
FAU guide frames"): the flux record for the spectrum's midpoint. Then:

* The **leader** opens the session and waits until every expected member
  is guiding, or until `spectrum_ready_timeout`; then it starts with the
  telescopes that are guiding. Past the timeout it waits on, up to
  `spectrum_partner_wait` from its readiness, for a member still
  preparing the spectrum (slewing, focusing, acquiring), and never for
  one whose observation of it has ended (failed). A member waits for the
  leader to open the session the same way, and leaves at once when the
  leader's observation has ended without it (`spectrum_missed`,
  `why: leader_failed`). MINERVA n20261213: a 6-13 min autofocus on one
  telescope made the other leave after 5 min, four times. A member that
  arrives after the exposure has started does not join it
  (`spectrum_missed`).
* For each frame, the leader asks the spectrograph service for a science
  exposure (`POST /expose` with the telescopes feeding it, under the
  service's names: `spectrograph.telescopes` in the enclosure config maps
  `t1` to `T1`).
* **Never without guiding.** No spectrum starts unless at least one
  telescope of the feed is guiding.
* **Dropping out.** During the spectrum every feeding telescope checks its
  guider and its mount every `spectrum_check_interval`. One that fails
  drops out: it is made safe and backs off, like after any error, and the
  spectrum goes on with the rest. The record says who dropped out and why.
  A leader that drops out keeps running the exposures; it reports the
  spectrum, then its own error is handled. If every telescope drops out,
  the observation fails; an exposure that has run `spectrum_keep_after`
  (120 s) is stopped -- read out and kept, `ended_by: stop`, the sidecar's
  `feed_lost_kept` true, event `spectrum_feed_lost_stop` -- and a shorter
  one is aborted. MINERVA n20261213: 17 min of a 30 min exposure on
  HIP57361 were thrown away when both telescopes lost the star in wind;
  legacy never aborted a spectrum for a guider loss.
* **Guiding lost.** A guider that gives up during the spectrum (`failed`:
  its own re-acquisitions spent) is started again on the same target at
  once (`guide_lost`, `guide_restarted`). The telescope stays in the feed
  while it acquires, as during its guider's own re-acquisition; the
  sidecar's `guide_restarts` counts the restarts per telescope. A
  restarting telescope does not count as guiding: no frame starts while
  every telescope of the feed is restarting, and an exposure whose every
  telescope has dropped out or is restarting ends as when the whole feed
  drops out (stopped and kept past `spectrum_keep_after`, else aborted). Only
  `guide_restarts` (3) failed restarts in a row -- a restart whose guider
  gives up again within `guide_restart_hold` (60 s) counts -- drop it.
  MINERVA 2026-12-15: T4's guider failed on its fourth star loss of the
  night; JDE: "we shouldn't just give up, we should restart the
  acquisition".
* **Riding through a blip.** A check that fails *transiently* -- a guider
  or mount read that times out, a device server's 0x502 ("my device timed
  out"), a refused or reset connection (`robofast.transient`) -- does not
  drop the telescope at once: it is ridden through for `spectrum_grace`
  (60 s) from the first such failure (`spectrum_blip`, then
  `spectrum_blip_over` when the checks pass again). A definite failure
  (the mount answers that it is not tracking, a failed guider) still drops
  it at once. The guider rides through the same blip itself
  (`device_grace`, docs/guider.md). MINERVA 2026-12-11 04:54 MST: a ~30 s
  network blip dropped T1 (one `Tracking` read timed out), T2 and T4 (their
  guiders failed on a mount and a camera timeout), and lost two spectra,
  T4's 23 minutes into 30.
* **Cleanup** (lease revoked, the generation over, the sequencer stopping)
  aborts the spectrograph job this sequencer started
  (`KiwiSpecRemote.abort`: bounded, never raises), and in parallel aborts
  the cameras and stops the guiders and any slews. It parks only after
  the spectrograph's abort has ended, or after `spectrograph_abort_wait`.
  The generation's fence also stops any new spectrograph job. At startup
  it aborts a spectrum that a crashed predecessor left running on its
  telescopes.
* **Preemption.** A leader preempted with `now` aborts its spectrum; with
  `now-after-readout` the frame in progress finishes. A member that is
  preempted only drops out. The observer console's `pause` (an operator
  hold) is such a preemption.
* **Calibrations.** An observation of kind `spectrograph_calibration`
  (`light=False`) is one `POST /calibrate` job: at MINERVA, biases and
  darks only (KiwiSpec is iodine only: no ThAr or fiber flats, and slit
  flats only once the LED is confirmed; `docs/kiwispec.md`, section 4).
  The calibration plan's `spectrograph` list makes one (see
  `sites/minerva/calibration.example.json`), and the sequencer takes it
  with the roof closed and no lease, in its closed phase. Biases and darks
  are true dark frames (shutter closed). Legacy took them as light frames
  (`docs/kiwispec.md`, section 3).
* **Autofocus.** The autofocus triggers run before spectra as well as
  before images: legacy `doSpectra` focused on the target before guiding.

### Spectrograph health

A spectrum that cannot be taken because of the spectrograph is not the
telescope's error:

* **Busy** (`SpectrographBusy`): another job holds the spectrograph -- the
  other enclosure's, after the service's bounded queue wait
  (`docs/kiwispec.md`, "Sharing the spectrograph"), or this sequencer's own.
  The observation is reported `interrupted` (re-queued) with a
  `spectrograph_busy` event. Nothing is counted.
* **Fault** (`SpectrographFault`): the service refused or failed the job
  (a warm CCD, SI Image not answering), did not finish it in time, or did
  not answer at all. The observation is reported `interrupted` (re-queued,
  not counted towards the request's `max_attempts`), with a
  `spectrograph_error` event. The telescope is **not** parked, backed off
  or counted towards its give-up: its guider is stopped and it asks its
  plan again. A spectrum or calibration that succeeds resets the count.
* **Marked down.** After `spectrograph_max_failures` (3) faults in a row
  the sequencer marks the spectrograph down: a `spectrograph_down` event
  (critical), the status snapshot's `spectrograph.down` (the observer
  console shows it as a critical alarm), and the plan is told
  (`set_spectrograph_available(False, why)`), so the dispatch scheduler
  stops scheduling `SPECTRUM` configurations. Imaging goes on. While it is
  down, a spectrum or spectrograph calibration the plan still hands out is
  not tried (no slew, no further fault): a `spectrograph_skipped` event
  (warning). A plan that is told gets it back `interrupted`; a fixed list
  (the calibration plan, a static plan) gets it `unsupported`, so the
  telescope takes the rest of its list and a calibration run ends.
  MINERVA dry run 2026-12-04: the morning calibrations' spectrograph
  calibration, re-queued by the calibration plan at the front of its queue,
  was handed out again at once and refused, every 0.5 ms for two hours,
  until the kernel killed the night for its memory.
* **No spin on one target.** Whatever the cause, a telescope that tries the
  same target 3 times in a row within 60 s (`target_quick_failures`,
  `target_retry_window`) and each try ends with no frame holds
  (`target_hold`, a warning; it stays in the generation, nothing is parked)
  for `target_retry_backoff` (30 s) before it asks its plan again, doubling
  with each hold in a row up to `target_retry_max` (600 s). A frame, a
  completed observation or another target resets it; a preemption or the
  spectrograph coming back up ends a hold early.
* **Recovery.** While it is down, the sequencer reads the service's status
  (fresh, `?refresh=1`) every `spectrograph_recovery_interval` (300 s,
  `spectrograph_check` events). With `spectrograph_auto_recover` (default)
  a check that answers with no alarms marks it up again. Either way the
  operator can clear it: `python -m robofast.console.hold CONTROL_DIR
  clear_spectrograph --operator NAME --reason TEXT` (through the
  enclosure's `operator_control` directory, like the console's pause).
  Marked up (`spectrograph_up`), the plan is told, the count is reset and
  idle telescopes are woken.
* **Restart.** With a restart hook (the spectrograph entry's `restart`),
  a check that finds the spectrograph PC's server unreachable (the
  service's `server_unreachable`) runs the hook, at most `max_restarts` a
  night, and checks again at once (`spectrograph_restart` events;
  docs/kiwispec.md, "Restarting the spectrograph PC's server").

Settings (`SequencerConfig`, defaults): `spectrum_ready_timeout` 300 s,
`spectrum_partner_wait` 1200 s,
`spectrum_check_interval` 2 s, `spectrum_grace` 60 s, `spectrum_poll` 2 s, `spectrum_margin` 180 s
(the bound beyond the exposure time), `locate_fiber` true, `locate_timeout`
60 s, `spectrograph_abort_wait` 10 s, `spectrograph_max_failures` 3,
`spectrograph_recovery_interval` 300 s, `spectrograph_auto_recover` true,
`spectrograph_queue_wait` 600 s, `target_quick_failures` 3,
`target_retry_window` 60 s, `target_retry_backoff` 30 s, `target_retry_max`
600 s.

### One clock for every night name

Every path that names a night or stamps a time on what it keeps takes
"now" from one injected clock (`robofast/clock.py`): the FITS writer
(`DATE`, the night directory and `NIGHT`, from the clock at
`StartExposure`; `DATE-OBS` is still the camera's) and its frame index,
the spectrum sidecars and their index (the record's `night` and
`sequencer_utc`), the raw spectrum's file name (the sequencer sends
`night` to the spectrograph service), the autofocus results and the
nightly plan record. All of them name the night by one rule,
`robofast.clock.NightRule`, from the config's `site` (`timezone`,
`night_rollover_hour`): the MST date of the evening at MINERVA. In
production it is the host's clock (NTP; see `docs/deploy.md`). The simulated night (`docs/demo.md`) runs a compressed
clock, and its outputs carry one night name, `n20261109`, everywhere.

## 4. The metadata: sidecars, and one legal raw file

The camera software's raw file is not legal FITS. The spectrograph service
rewrites it once, in place, and only after the rewritten file is verified
(valid FITS, identical pixels, checksums; `docs/kiwispec.md`, "The raw
file"): one copy at rest. Everything robofast knows about a spectrum goes
into a JSON **sidecar** (`robofast/spectra.py`):

```
<data_root>/<site>/kiwispec/n<YYYYMMDD>/<raw file name>.json
<data_root>/<site>/kiwispec/n<YYYYMMDD>/n<YYYYMMDD>.kiwispec.spectra.jsonl   (index)
```

A sidecar holds:

* the raw file name and the spectrograph service's result;
* the requested feed, the telescopes at the start (`telescopes`) and at
  the end (`telescopes_end`), and who dropped out and why (`dropped`);
* each telescope's guide statistics at the end of the frame (`guide`:
  state, residual rms, flux, and so on, from the guider's status);
* the flux record's source (`flux_source`: `fau` at MINERVA), its counts
  (`fau_counts`, per telescope in `spectrograph.fau`) and the
  flux-weighted midpoint (seconds, UTC, JD), what ended the exposure
  (`time` or `counts`), the iodine position, and the raw file's rewrite
  (`fits`: the pixels' SHA-256 and the FITS `DATASUM`);
* the target (with its astrometry), the site and the request ids;
* `barycentric`: computed with astropy at the flux-weighted midpoint. If
  there is no flux record (no guider reported, too little of the exposure
  covered), the middle of the exposure is used, and `midpoint_source`
  says which (`fau`, `expmeter` or `geometric`). It contains:
  * `bjd_tdb`: the midpoint in TDB plus the light travel time to the
    solar-system barycentre;
  * `barycentric_correction`: the RV correction in m/s
    (`SkyCoord.radial_velocity_correction`);
  * the coordinates used, with the proper motion propagated from `epoch`
    to the midpoint.

  `tests/core/test_rv_spectra.py` checks the computation against astropy's
  documented value (20.077135 km/s for the Keck example, 2016-06-04) and
  checks the light travel time against an independent Roemer-delay
  calculation.

Sidecars are written atomically and never overwritten. Calibration frames
get sidecars too, without the barycentric block. The plan's `report`
carries the sidecar paths as the observation's files, so the request API's
data pointers lead to them.

## 5. What is left

* The iodine calibration is a plan, not a pipeline: B stars through
  iodine and templates are scheduled requests (`docs/kiwispec.md`, section
  4); nothing yet checks that a night got its B star.
* Sharing the spectrograph between the two enclosures is first come,
  first served with a bounded wait (`docs/kiwispec.md`); the two dispatch
  schedulers do not plan around each other's spectra, and the guider's
  backlight request does not wait in the queue yet.
* The observer console shows a spectrograph marked down as an alarm; the
  operator's clear is a command-line tool for now (a console button is left
  for the console's next round).
