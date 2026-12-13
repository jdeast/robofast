# Night telemetry recorder

`robofast/telemetry.py` keeps the evolving state of the night with the
night, so that a night can be reconstructed afterwards: where each mount
pointed and whether it tracked, the focuser, the guider's state and
residuals, the enclosure, the spectrograph's pressures and temperatures,
and the weather values and verdicts. The timeline and plan record keep the
*sequence* of events; this file keeps the *conditions* between them.

It records what the observer console sees. It runs the console's own
aggregator (`robofast/console/aggregate.py`, docs/console.md) on a timer, so
it reads the same sources with the same bounds and adds no read of its own:

* the safety supervisor's `GET /status`;
* the weather bridge's `GET /weather/status`;
* the sequencer's `status_file` snapshot and its value registry;
* each telescope's guider, `GET /status`;
* the spectrograph service's `GET /status` and its readings;
* the operator holds and the disk watch's status file.

Nothing in it commands anything. Each read is a `GET` bounded by
`status_timeout`, or a file read. A source that does not answer is recorded
as unreachable (`"ok": false`, with the error in the alarm text). If a whole
snapshot fails, or takes longer than `snapshot_timeout`, the recorder writes
an error line and keeps going.

## Files

Both files go in `night_dir`. `<night>` is the site's night name
(`robofast/clock.py`, `NightRule`, from the enclosure config's `site`), and a
new file starts at the rule's rollover:

| File | Cadence | Format |
|---|---|---|
| `telemetry-<night>.jsonl.gz` | every `interval` (10 s) | one JSON line per snapshot. Each line is its own gzip member, so `zcat` reads the file as one stream. |
| `weather-<night>.jsonl` | every `weather_interval` (60 s) | plain JSON lines |

Each line is written, flushed and closed at once, so a crash loses at most
the snapshot it was writing. If a crash leaves a partial gzip member or a
partial line at the end, the recorder cuts it off the next time it opens the
file. To read either file in Python, use `robofast.telemetry.read_lines(path)`.

One line takes about 1.5 to 2 kB of JSON for an enclosure with two
telescopes and a spectrograph, and about 0.9 kB on disk. A 12-hour night is
then about 4 MB per enclosure.

## Running it

```
python -m robofast.telemetry --config /etc/robofast/console.json
```

`--config` takes the console's config. The recorder uses its `enclosures`,
`status_timeout` and `diskwatch`, and its own `telemetry` section, which the
console ignores:

```json
"telemetry": {
  "night_dir": "/var/lib/robofast/nights",
  "interval": 10,
  "weather_interval": 60
}
```

It can also take one enclosure config, with `--night-dir`. Flags
`--night-dir`, `--interval` and `--weather-interval` override the section.
`--once` gathers one snapshot, prints its telemetry line and writes nothing.
`deploy/robofast-telemetry.service` is an example unit.

| Key | Default | Meaning |
|---|---|---|
| `night_dir` | required | where the files go (relative to the config) |
| `interval` | 10 | seconds between telemetry lines |
| `weather_interval` | 60 | seconds between weather lines |
| `exclude` | `[]` | more registry names to leave out (`fnmatch` patterns), on top of the built-in list |
| `status_timeout` | the console's | the bound on each read (s) |
| `snapshot_timeout` | 8 | the bound on a whole snapshot (s) |

## The telemetry line (schema 1)

Every line has `t` (UTC, ISO 8601), `night` and `v` (the schema version, 1).
The rest is either `error` (the snapshot failed) or:

```
enc.<enclosure>:
  sup        the supervisor: ok, shutter, safe, reason, open_allowed, fault,
             shutter_hold_for, duty, heartbeat_age, orphaned_for, mode (its name),
             lease {id, holder, live, opened, revoked, released, quarantined}
             (never the token), holds {telescope or "enclosure": reason}.
             {"ok": false} when unreachable.
  wx         the weather verdict: safe, reason (the supervisor's: what it
             enforces), bridge {ok, safe, state, would_close}. The values
             themselves are in the weather file.
  seq        the sequencer: running (snapshot fresh), age, generation,
             quarantined, needs_operator, spec {down, failures, restarts}.
  tel.<t>    state, exposing, consecutive_errors, frames_failed,
             current {request, configuration, observation, leader},
             hold (its reason), manual,
             values  every registry value named "<t>.<name>", keyed by <name>
                     (tel.alt, tel.az, tel.tracking, focuser.position,
                     focuser.temperature, rotator.position, camera.ccd_temp,
                     guide_rms_arcsec, ...),
             stale   the names among them that are stale,
             guider  {ok, state, reason, guide_mode, reacquisitions, offloads,
                     tm (the guider's telemetry summary: residual_rms, residual_x/y,
                     x, y, flux, fwhm, correction, loop_rate, latency_*, ...),
                     mount_offset, tiptilt}
  values     registry values not under a telescope (enclosure.*, weather.*, sky.*)
  stale      the names among them that are stale
  spec       the spectrograph: ok, busy, job {id, kind, state, phase, error,
             frames_done, frames, object}, readings {name: value} with
             structured readings flattened (chiller.temp,
             thermal_enclosure.sensors.<s>), led_on, backlight_on
  alarms     the ids of the alarms the console shows now
site.alarms  site-wide alarm ids (the disk watch)
alarm_text   {id: [level, source, text]} for each alarm id that has not yet
             appeared in this file
```

To keep lines small, the recorder rounds floats to 6 significant digits
(3 decimals above 10^6), cuts strings at 120 characters, and leaves out lists
and mappings in the registry. It also leaves out what does not change during
a night: the static registry values (`site.*`, `software.*`, `tel.eqsys`,
`tel.driverinfo`, the camera's name, sensor, pixel size, gain, size and
readout modes), the supervisor and sequencer timelines, the plan record, the
request queue, the throughput trend and the disk watch rows. An alarm's text
is written once per file, and only its id after that.

A registry value keeps its last reading until it goes stale. Many of the
per-telescope values are published at events (a light exposure starting, a
frame ending, an autofocus, while guiding), not on a timer, so between
events they show as `stale`. The mount's position, the focuser and the PWI
report's values are also published on a timer ("Published between events",
below).

Example (one enclosure, 1705 bytes of JSON, the fake sources of
`tests/core/test_telemetry.py`):

```json
{"t":"2026-12-12T03:00:00+00:00","night":"n20261211","v":1,"enc":{"aqawan1":{"sup":{"ok":true,"shutter":"OPEN","safe":true,"reason":"weather safe","open_allowed":true,"fault":"enclosure reports Fault (motor overcurrent)","heartbeat_age":3.5,"lease":{"id":7,"holder":"aqawan1-sequencer","live":true,"opened":true,"revoked":false,"released":false,"quarantined":false}},"wx":{"safe":true,"reason":"weather safe","bridge":{"ok":true,"safe":true,"state":"safe","would_close":["rain (shadow)"]}},"seq":{"running":true,"age":2.1,"generation":3,"quarantined":false,"needs_operator":false},"tel":{"t1":{"state":"observing","exposing":true,"consecutive_errors":0,"current":{"request":17,"observation":"HD 1"},"values":{"focuser.position":4321,"focuser.temperature":3.2,"guide_rms_arcsec":0.41,"tel.alt":61.2346,"tel.az":181.5,"tel.tracking":true},"stale":["focuser.temperature"],"guider":{"ok":true,"state":"guiding","reason":"","tm":{"residual_rms":0.31,"flux":12000.0,"fwhm":2.1,"loop_rate":4.0}}},"t2":{"state":"idle","exposing":false,"values":{"tel.alt":45.0}}},"values":{"enclosure.shutter":"OPEN","weather.temperature":5.12346},"spec":{"ok":true,"busy":"expose","job":{"id":3,"kind":"expose","state":"running","phase":"exposing","frames_done":0,"frames":1,"object":"HD 1"},"readings":{"ccd_temp":-90.1,"chiller.temp":14.97,"chiller.setpoint":15.0,"chiller.fault":null,"expmeter_total":123456.0,"spec_pressure":0.00412,"thermal_enclosure.inside_avg":20.01,"thermal_enclosure.sensors.a":19.9,"thermal_enclosure.sensors.b":20.1},"led_on":false,"backlight_on":false},"alarms":["291a5c114311e3d4","a714b7ab40c6ef2b","e638aa9119fdb976","2514dc4b2d6130b3","d5851a78f8073d6e","3c2bb673150afbab","8e2393533b1ecc2c"]}}}
```

## The weather line (schema 1)

```
t, night, v
enc.<enclosure>:
  safe, reason   the supervisor's verdict (what it enforces)
  bridge         {ok: false} when unreachable, null when no bridge is configured, else
                 ok, time (the bridge's), safe, state, limits (the limit set in use),
                 reasons, would_close, rain_until, alarms,
                 sources.<name> {state (the source's verdict), required, fresh, age,
                                 reasons, values {name: value}}
                 An enclosure that reads the same bridge as one before it records
                 {"ok": true, "same_as": "<enclosure>"} instead of repeating it.
```

Example (533 bytes):

```json
{"t":"2026-12-12T03:00:00+00:00","night":"n20261211","v":1,"enc":{"aqawan1":{"safe":true,"reason":"weather safe","bridge":{"ok":true,"time":"2026-11-15T07:00:00+00:00","safe":true,"state":"safe","limits":"close","reasons":["would close: rain (shadow)"],"would_close":["rain (shadow)"],"rain_until":null,"alarms":["rain sensor fault? rain held since T while redis.humidity < 40%"],"sources":{"ridge":{"state":"safe","required":true,"fresh":true,"age":12.0,"reasons":[],"values":{"humidity":31.0,"wind_speed":4.5,"zz_other":1.0}}}}}}}
```

## Published between events

Two publishers keep values fresh between events, for the recorder and the
console alike:

* **The PWI status** (`robofast/sequencer.py`, "Telemetry between events").
  The sequencer service reads each telescope's PWI server `Action("Status")`
  every `pwi_status_interval` (15 s; 0 turns it off; each read bounded by
  `pwi_status_timeout`, 5 s; both in the enclosure config's `sequencer`
  section), whether the telescope is idle, slewing or guiding. It is a read
  on its own *passive* grant (`robofast/owner.py`): no lease, no command,
  and it never changes the device's state. A read that times out or fails
  does not drop the owner's driver and reconnects nothing, now or at the
  observing task's next command (PWI2 stalls around focuser moves on site).
  While the owner has no connected driver, the round is skipped rather than
  connecting. It also skips a round while the telescope has a command
  queued or running. After a failure that telescope backs off: the wait
  doubles (from twice the interval) up to 120 s, and is back to the
  interval after a read that works. A failure is logged at most once a
  minute per telescope. It publishes, per telescope, with
  `max_age` three intervals:

  | Name | From the report | Unit | FITS keyword |
  |---|---|---|---|
  | `tel.alt`, `tel.az` | `pwi.alt_deg`, `pwi.az_deg` | deg | `ALT`, `AZ` (as the frame pipeline) |
  | `tel.tracking` | `pwi.tracking` | | `TRACKING` |
  | `mount.alt_rms_error_arcsec`, `mount.azm_rms_error_arcsec` | `rms_error_arcsec.alt`, `.az` (PWI2 only) | arcsec | none |
  | `focuser.position` | `pwi.focuser_position` | um | `FOCPOS` only with a focuser device in `images` |
  | `rotator.pwi_mechanical` | `pwi.rotator_mech_deg` | deg | none |
  | `ota.m1_temp`, `ota.m2_temp`, `ota.m3_temp`, `ota.ambient_temp`, `ota.backplate_temp`, `ota.fans_on` | `ota.*` (where PWI reports them) | C | none |

  While PWI reports itself not connected to the mount controller, the
  `tel.*` values are not published (its position is then not the mount's).
  The rotator angle is not `rotator.mechanical`: the PA calibration reads
  that name, and a telescope without a rotator device has its calibration
  at mechanical angle 0. A telescope whose mount is not robofast's PWI
  server (no `Status` action) is not read.

* **The enclosure controller** (`robofast/registry.py`, `Telemetry`). The
  Aqawan server's fault channel (`Action("Faults")`, which the safety
  supervisor already reads every pass) carries the PAC STATUS's readings as
  `pac`; the supervisor shows them in its `GET /status` as `pac`, with their
  age, and the sequencer's 10 s enclosure poll publishes them, status only,
  measured when the PAC was read. No new request reaches the PAC.

  | Name | Unit |
  |---|---|
  | `enclosure.temp.panel_exhaust`, `enclosure.temp.encl`, `enclosure.temp.encl_exhaust`, `enclosure.temp.encl_intake` | C |
  | `enclosure.humidity` | % |
  | `enclosure.door.entry1`, `enclosure.door.entry2`, `enclosure.door.panel` | |
  | `enclosure.fault`, `enclosure.error` (the PAC's own flags; the supervisor's verdict is `sup.fault`) | |
  | `enclosure.op_mode` (the PAC's mode, e.g. `AUTO`; robofast's is `enclosure.mode`) | |
  | `enclosure.lights_on` | |

## Not recorded yet

These quantities exist in robofast, but nothing the aggregator reads
publishes them. Each one has to be added to the sequencer's value registry,
or to a status endpoint, before the recorder can keep it:

* the PDU outlet states (the PDU server's `Action("Status")`) and the lamp
  switch (the Pulizzi server's `Action("status")`);
* the focuser temperature and the rotator's sky angle (`rotator.position`)
  between events: the PWI report has neither, so they are still published
  only when a light exposure starts (and only with a focuser or rotator
  device), and the focuser temperature at an autofocus.
