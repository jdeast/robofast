# Morning report and nightly QA

After dawn, `python -m robofast.morning` summarizes the night from the
files it left behind -- no device is read:

```sh
python -m robofast.morning --night n20261109 --data-root /data \
    --plan-record /var/lib/robofast/plans/plan-2026-11-09.jsonl \
    --log /var/log/robofast/supervisor.log --log /var/log/robofast/sequencer.log \
    --out /var/lib/robofast/reports [--history DIR] [--notifier notifier.json] \
    [--throughput sites/minerva/throughput.example.json] \
    [--site-config /etc/robofast/aqawan1.json] [--log-timezone UTC] \
    [--weather /var/lib/robofast/telemetry] [--weather-config sites/minerva/weather.yaml] \
    [--raw-dir /Data/kiwispec-raw [--stamp-region 905:987,950:1051] [--stamp-max 36]] \
    [--no-plots]
```

It writes `report-<night>.md` and `report-<night>.json` to `--out` and, with
`--notifier`, sends the Markdown through every sink of the notifier's config
(`docs/notifier.md`), subject "robofast <night>: all good" or "needs a look".
Each sink's outcome is logged and kept in the JSON as `sent` (`time`,
`subject`, `sinks`: `"sent"` or the error). If no sink sent it, the command
exits 1.

Service logs run across nights, so the report keeps only the log events of
`--night`. With `--site-config` (any config with the site's `site` section),
the site's night rule decides (`robofast/clock.py`, `NightRule`), reading the
logs' timestamps in `--log-timezone` (default: the site's zone). Without it
every event of the logs is kept (give a site config for a real site).

**Times.** The logs' timestamps are local and naive; the report reads them
in `--log-timezone` (default: the site's zone; without a site config, the
host's) and gives every time in UTC: ISO 8601 with `+00:00` in the JSON,
`2026-12-15 01:46:25Z` in the Markdown, with the site's local time in
parentheses where it matters (closes, weather interruptions). The night
rule's rollover is local noon, so a night's report also covers that
afternoon (daytime tests, for instance).

**Why unsafe.** The safety supervisor reads only the safety monitor's
`IsSafe`, so its own reason is `SafetyMonitor.IsSafe=False`. On each new
unsafe verdict it also asks the monitor's `Action("WeatherStatus")`
(robofast's weather server: the weather bridge's reasons; a passive, 1 s
best-effort read) and logs them as the `unsafe` event's `why`. The report
shows that `why`, or else the bridge's `reasons` from the telemetry
recorder's weather line nearest the event (`--weather`: the
`weather-<night>.jsonl` file or its directory, docs/telemetry.md; within two
of its intervals), after the close or interruption, e.g. `-- weather
bridge: sun: altitude=34.9 > 6 (open limit)`. JSON: `cause`.

Each close is tracked per enclosure (a sequencer's events count for its
own enclosure, `aqawan1-sequencer` for `aqawan1`): its "why" is the last
`unsafe`, `lease_revoked`, `idle_release`, `close_requested`,
`close_without_park_wait`, `plan_exhausted` or `night_over` since that
enclosure opened, or a `lease_released` if nothing else said why.

## Plots

With matplotlib (the `plots` extra: `pip install ".[plots]"`), the report
writes PNGs next to itself, links them under "Plots" and attaches them to
the email (the email sink attaches a notification's files; other sinks
ignore them). Without it, or if a plot fails, the report still goes out and
says the plots were skipped. `--no-plots` turns them off.

- `weather-<night>.png` (with `--weather`), one for the site (the weather
  is the site's, not an enclosure's): rain, pressure, wind gust, wind, wind
  direction, humidity, dew point, temperature, sky temperatures, the
  all-sky clear fraction and the Sun's altitude, as legacy's plot had them.
  The bridge's close limits are shaded red and its open limits dashed:
  from `--weather-config` (the bridge's own config, dynamic limits
  included), else the limits its reasons quote during the night. The Sun
  above -12 deg is shaded yellow, every enclosure closed grey. What differs
  per enclosure is drawn per enclosure: a "requests" panel with a row each
  (its sequencer waiting for a lease, the lease held, the roof open; open
  and close commands as markers, a close for the weather in red), the
  verdict panel's supervisor verdict (a line each, beside the bridge's), and
  the supervisor's decisions as vertical lines in the enclosure's own line
  style (opened green, closed black, closed for the weather red, unsafe
  thin red).
- `timeline-<night>.png`: a row per telescope, under a strip that shows its
  enclosure open (green) or closed (grey), then a row for the spectrograph
  (its calibrations and spectra). What the telescope did, from the
  sequencer's events: slewing (a sky target, `target_start` to
  `on_target` or a failure), acquiring, FAU autofocus, guiding, exposing,
  calibration (a calibration target: the spectrograph's, while the
  telescope is parked and its lane busy, or its own camera's biases and
  darks), manual (an operator's session). While it did nothing, the most
  binding reason that held, in this order: dropped (gave up), shutter
  lockout (the supervisor's "no reopen for N s" alarm, until then or the
  roof opens), operator hold (pause, park or manual through the hold
  console, from its log lines or a `preempt_requested` naming one, until
  resume or release), error backoff, waiting for lease, dropped (camera
  disabled), enclosure closed; else done or idle. After its sequencer's last
  event a telescope is "unknown": no state is drawn on to the edge.

- `stamps-<night>.png` (with `--raw-dir`, the spectrograph's raw data,
  read only): postage stamps of the night's KiwiSpec frames, as legacy's
  `Plot_fits.py` drew them: 82 x 101 px cutouts (`--stamp-region
  y0:y1,x0:x1`, 0-based, end exclusive; the default `905:987,950:1051`
  holds one order's four MINERVA fiber traces mid-detector, labelled
  T1-T4, and none of the neighbouring orders' traces, which are ~74 rows
  away), a 5-95 %
  stretch, each titled by its file and its IMAGETYP and object; test frames
  (IMAGETYP `test` or "test" in the name) in red. The frames are those the
  spectrograph's sidecars list (every science frame, the first and last of
  each calibration kind, at most `--stamp-max`, science evenly sampled);
  without sidecars, the raw directories' `<night>.*.fits`. A file is looked
  for in `<raw-dir>/<night>/`, the next day's directory and `<raw-dir>`: the
  KiwiSpec PC names its directories for the UTC date and its files for the
  sequencer's night (`n20261216/` holds `n20261215.*`). Only the stamp's rows
  are read, from SI Image's raw file or the legal FITS robofast makes of it,
  within a time budget (180 s: the share may hang); a frame not found,
  unreadable or not read in time is an empty stamp, listed under "Plots".

The weather and timeline plots span an hour either side of the Sun below the horizon (from the weather
lines), else the data's span, in UTC.

| Section | From |
|---|---|
| Unattended with no hardware watchdog (first, in bold, when it happened; JSON `unwatched`) | the supervisor's `unwatched` events (a site's `safety.allow_unattended_without_watchdog`, docs/modes.md). Not a QA "look": the site chose it |
| Enclosure: open time (in all and per enclosure), each close and why | the timeline lines of the supervisor's log (`enclosure_open`/`enclosure_closed`, the reason events before it, above); for the safety monitor's bare verdict, the bridge's reasons |
| Weather interruptions | `unsafe` events, with the bridge's reasons |
| Per telescope: light frames, exposure, spectra time, plate solves, median pointing offset, zero points per filter and their change against earlier reports | the frame index (`*.frames.jsonl`), the spectrum sidecars, `--history` (default `--out`) |
| Requests: outcomes, failures, ToOs, preemptions | the plan record |
| Autofocus results and the seeing trend | the plan record's `autofocus` entries |
| Guiding rms, fiber flux (flux-record counts/s: FAU guide frames, relative), acquisition methods | the sidecars; the sequencer's `guiding` events (`acq_method`, `docs/acquisition.md`) |
| Spectrograph frames by kind (science, ThAr, flats, biases, darks) | the sidecars |
| Thermal enclosure (when it was logged): samples, the set point, inside, inside air, outside and controller temperatures (min, median, max), the worst inside - set point, samples off the set point, the longest gap | `<night>/thermal_enclosure.jsonl` under `--data-root`, the KiwiSpec service's `thermal_enclosure.log_dir` (docs/kiwispec.md, "The thermal enclosure") |
| Alarms (incl. pointing drift, recovery, giving up) and anomalies (errors, dropped telescopes, recovery) | the timeline |
| Throughput (with `--throughput`): per telescope, port and filter, tonight's clear-night zero point above the atmosphere, the trend's level, efficiency, change against the baseline and slope, events and alarms | the throughput monitor (docs/throughput.md): the report first ingests the night's frame indexes into its store and writes its status file |

**QA verdict** (`QAConfig`): a zero point more than `zp_drop` (0.3 mag)
fainter than the history's median, guiding rms above `guide_rms` (1
arcsec), a median pointing offset above `pointing_offset` (30 arcsec),
`autofocus_failures` (2) or more failed autofocus runs, a telescope that
gave up, failed observations, thermal enclosure samples off the set point
(the KiwiSpec service's `tolerance`); with `--throughput`, a throughput alarm or a
step (up: a cleaning; down: dew, a cover) found tonight.

The e2e night (`tests/e2e/test_rv_night.py`) ends by building its report
(written next to the night's outputs, `report-<night>.md`) and checking
every section saw what the night did.
