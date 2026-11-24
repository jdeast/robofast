# Site weather bridge

Roadmap step 4 (`docs/design.md` section 8): turn a site's real weather
feeds into the Alpaca SafetyMonitor + ObservingConditions that the safety
supervisor reads.

```
site Redis --RESP--> sources --> evaluator --> WeatherState --Alpaca--> supervisor
site pages --HTTP--> (fetch,     (staleness,    (weather_server.py)
 (SAO ridge,          parse,      limits,
  cloud page)         timestamp)  hysteresis,
                                  rain)
```

> **Rain is enforced at MINERVA from the site Redis WXT510** (JDE
> 2026-11-23), with the intensity gate, the counter glitch guard and the
> sensor-fault alarm described under [Rain](#rain). The ridge page's WXT rain
> and the MEarth 998 sentinel stay shadow-only (`would close: rain ...`).

| Module | Role |
|---|---|
| `robofast/weather_sources.py` | `WeatherSource`, `Reading` (values + the data's own time, per field where the data has it), HTTP fetch with basic auth from a credentials file, the Redis source, the Sun as a source, units |
| `robofast/resp.py` | a minimal read-only Redis client (SELECT/MGET only) |
| `robofast/sites/minerva.py` | MINERVA adapter: the ridge station page, the cloud-sensor page, the (disabled) MEarth page; a plug-in (docs/plugins.md), loaded because `sites/minerva/weather.yaml` lists it in `plugins` |
| `robofast/weather_eval.py` | limits (static and dynamic), hysteresis, per-source and per-field staleness, rain (enforced or shadow), required/advisory combiner |
| `robofast/sun.py` | the Sun's altitude, from astropy (offline-safe) |
| `robofast/weather_bridge.py` | config, poll/evaluate/publish loop, command line (shadow mode) |
| `robofast/weather_server.py` | the Alpaca server it publishes to |
| `robofast/testing/redis_feed.py`, `weather_feed.py` | fake Redis and SAO-page servers for tests |
| `sites/minerva/weather.yaml` | MINERVA's config, each limit commented with its legacy origin |

## Running

```
# Shadow mode: fetch, evaluate, log one line per poll; serve nothing.
python -m robofast.weather_bridge --config sites/minerva/weather.yaml --shadow

# Serve Alpaca on the config's `listen` address.
python -m robofast.weather_bridge --config sites/minerva/weather.yaml
```

`--shadow` is the bridge's own flag: it runs the weather bridge alone, with
no Alpaca server, to compare its verdicts with the legacy system's. To run
the whole of robofast alongside a legacy system -- the supervisor and the
sequencer computing and logging what they would do, commanding nothing --
serve the bridge normally and put the enclosure in its `shadow` operating
mode (docs/modes.md).

`--once` polls once, prints and exits (0 if safe); `--json` prints each poll
as a JSON object; `--poll-interval` overrides the config. Dependencies:
`pip install --group core` (astropy, httpx, PyYAML).

Point the supervisor's `devices.safetymonitor` and
`devices.observingconditions` at the bridge's `listen` address. The
supervisor's `stale_after` (default 60 s) is compared with
`TimeSinceLastUpdate("")`, which is the time since the bridge's last
evaluation (every `evaluate_interval`, 5 s), not the age of the weather
data; data age is already part of `IsSafe`.

### Shadow mode at MINERVA, from any host

The bridge needs Python >= 3.12, which the site gateway (Ubuntu 12.04,
Python 2.7) does not have; run it on any machine that can reach

- `starlord.sao.arizona.edu:6379` (Redis, TCP; db 7),
- `http://linmax.sao.arizona.edu/weather/weather.cur_cond` (ridge page),
- `http://linmax.sao.arizona.edu/temps/sky_temps_now` (cloud page, HTTP
  basic auth).

Check reachability first (`nc -vz starlord.sao.arizona.edu 6379`; `curl -sS`
the ridge page). Then:

```
git clone https://github.com/jdeast/robofast && cd robofast
python3.12 -m venv .venv && . .venv/bin/activate
pip install --upgrade "pip>=25.1" && pip install --group core

# The cloud page's credentials, as the site publishes them to us: username
# on line 1, password on line 2. Never commit this file or put the
# credentials in the config.
install -m 600 /dev/null ~/.config/robofast/sao-weather.credentials   # then edit it

python -m robofast.weather_bridge --config sites/minerva/weather.yaml \
    --shadow --json >> weather-shadow.jsonl
```

The config's `credentials_file` is `~/.config/robofast/sao-weather.credentials`;
`~` and `$VARS` are expanded, so a different location can be given with
e.g. `credentials_file: $SAO_WEATHER_CREDENTIALS` in a local copy of the
config. Without the file the cloud page is unknown (advisory: logged, not
unsafe). One JSON line per poll (60 s) holds the verdict, every source's
values and notes, and `would_close`; grep it for `would close: rain` to
measure the rain false-positive rate, and compare `redis.wind` with
`ridge.windSpeed` to settle the wind unit. Run it under `nohup`, tmux or a
systemd user unit; it never writes to Redis or anything at the site.

## Behaviour

- **Staleness per source, every evaluation.** Each reading carries the time
  its data was measured (from the data). Data older than the source's
  `stale_after`, or more than `max_clock_skew` in the future, makes the
  source *unknown*. Evaluations run every `evaluate_interval` on the cached
  readings, so data goes stale between polls too.
- **Staleness per field.** A field with its own timestamp (Redis
  `boltwood_time`, `mbolt_time`) goes stale on its own bound: it becomes
  missing (a cloud sensor then falls back to the next in its group; a
  limited field that is missing makes the source unknown).
- **Fail closed.** A fetch that errors, times out (`timeout` per source) or
  does not parse makes its source unknown at once; the last good values are
  dropped, not kept. An error inside an evaluation publishes unsafe. The
  Alpaca server reports unsafe if the bridge stops publishing for
  `server_stale_after`.
- **Limits** are `[low, high]` per field (inclusive, `null` = open-ended),
  in the field's units, with a stricter `open` pair and a looser `close`
  pair (`close` defaults to `open`; an `open` limit looser than its `close`
  limit is a config error).
- **Dynamic limits** (`dynamic_limits: {field: {enabled, field, side,
  open_offset, close_offset, range}}`) take one side of a field's limits
  from another field of the same reading. Off unless `enabled: true`; a
  value outside `range` or missing falls back to the static limits (noted).
- **Hysteresis input: the bridge's own previous verdict.** While the bridge
  last said safe, the close limits apply; otherwise (including at startup)
  the open limits do. The supervisor only opens while the bridge says safe,
  so "bridge safe" is a fail-safe stand-in for "enclosure open": reading the
  shutter would add a device dependency and a failure mode for no gain. The
  one difference from legacy: with the enclosure closed for some other
  reason (no lease) while the bridge is safe, legacy would require the open
  limits again before opening; here conditions must have passed the open
  limits when the bridge last became safe, and stayed inside the close
  limits since (plus the supervisor's reopen hold).
- **Groups.** A group (`groups: {sky: [mearth, aurora]}`) is decided by its
  first field with a valid value, as legacy chose its cloud sensor; none
  valid is unknown. The group's value is a derived field (`sky`), servable
  as SkyTemperature.
- **A failed fetch** (a timeout, a refused connection, an HTTP error, a
  reply that does not parse) is not by itself unknown: the source's last
  good reading is judged as before, with `fetch failed: ...` as a note,
  until that reading is older than the source's `stale_after`; then the
  source is unknown ("stale ...; fetch failed: ..."). A failure before any
  good reading is unknown at once. (Night 2026-11-21, 02:12:44 UTC: one
  Redis read timed out, the required source went unknown at once, and the
  roof closed and reopened.) The hysteresis and the rain hold are those of
  that reading: re-judging it changes neither.
- **Combiner.** Unsafe if any source (required or advisory) is unsafe, or
  enforced rain is being held; unknown (unsafe) if a required source is
  unknown or every fetched source is unknown; otherwise safe. So an
  *advisory* source that fails, times out or goes stale does not close
  anything (it is listed in the reasons as `(advisory)`), but one that
  answers with a value outside its limits does. A config needs at least one
  required source besides the Sun.
- **Shadow sources** (`shadow: true`; the `allsky` type is always shadow)
  are fetched and judged like the others, and their status is in every
  evaluation (`sources`, marked `"shadow": true`, the log line, `--json`),
  but they take no part in the combiner: not their state, reasons or rain.
  A shadow source cannot be required, cannot feed ObservingConditions, and
  does not count as the required source a config needs. The `allsky` type
  reads the all-sky cloud map's `latest.json` (`path`; with `camera`, that
  camera's own map, else the pooled one; docs/allsky.md) and gives
  `clear`, `zenith60_clear`, `coverage`, `trend_per_hour` and `frame_age`.
- **All-sky cameras** are listed in the config's top-level `allsky`
  section (`cameras`, the watcher's settings, and the sources'
  `stale_after` and `limits`; docs/allsky.md). Each listed camera becomes a
  shadow source `allsky_<camera>`, and with two or more the pooled map is
  the shadow source `allsky`. No camera listed, no all-sky source. A
  source of the same name under `sources` is an error.
- **Reasons** (which limit tripped, which source is stale, what would close
  if rain were enforced, ...) are in the status JSON: `GET /weather/status`
  on the Alpaca server, and `Action("WeatherStatus")` on the SafetyMonitor.

### Rain

Rain is detected three ways: the *increase* of a cumulative counter within
`window` seconds of data time (`rain_counters: {field: {window,
threshold, max_step}}`; a decrease is a counter reset and history restarts
there, and each counter yields `<field>_rate` in units per hour); a rate field
above a threshold (`rain_rates: {field: threshold}`, e.g. the WXT's
`rain_intensity` in mm/h); or a source flagging rain itself (the cloud
page's `rain_values` sentinel). Rain holds for `rain_hold` seconds (MINERVA:
3600, "any rain in the last hour means closed") after the last detection.

- **Counter glitch guard** (`max_step`, per counter, default 5 counter units
  (mm); `null` turns it off). A rise above `max_step` between two samples is
  not rain: the counter's history restarts there (a new baseline), as for a
  reset, and the bridge logs a warning (`counter jump (+... in one sample
  ...): new baseline, not rain`, also a note on that evaluation). Daily and
  yearly resets (decreases) work as before. A real rise that large between
  two samples (> 30 mm/h for 10 minutes at 60 s polls) is still caught by
  the rate rule.
- **Intensity gate** (`rain_rate_gate`, per source, off unless set). A
  `rain_rates` trigger counts only if the source's humidity
  (`humidity_field`, default `humidity`) is at least `humidity` (default
  75 %; `null`: no humidity path) **or** the rate has been above its
  threshold in `consecutive` polls in a row (default 3). Polls are distinct
  readings (a repeated reading counts once); a missing value or a gap
  longer than the source's `stale_after` restarts the count. With humidity
  missing or stale, only the consecutive path applies. A gated trigger is a
  note: `... not counted yet: poll 1 of 3 in a row, humidity 50 < 75`. It
  applies to every `rain_rates` field of the source (MINERVA: rain and hail
  intensity); the counter rule is not gated.
- **Sensor-fault alarm** (`rain_fault_alarm`, per source, off unless set;
  `humidity_field`, `after` default 7200 s, `humidity_below` default 40 %).
  When *enforced* rain has been held for more than `after` seconds while
  this source's humidity has stayed below `humidity_below` for that whole
  time, the evaluation carries an alarm in `alarms` (status JSON, the
  shadow-mode line, a `WARNING ALARM: ...` log line when it first appears,
  and a warning on the console's alarm list): `rain sensor fault? rain held
  since ... while redis.humidity < 40% since ...: check the rain and
  humidity sensors; the rain hold stays`. **The hold is never lifted
  automatically**: a human decides.

Each source has `enforce_rain` (default true). With `enforce_rain: false`
its rain is evaluated and held exactly the same way, but only *reported*:
the reason reads `would close: rain: <why> at <time>; holding until <time>
(rain not enforced)`, it is listed in the status JSON's `would_close`, and
`IsSafe` is unaffected; missing rain data from such a source is a note, not
"unknown". `enforce_rain_values: false` keeps a source's own rain flags
(`rain_values` sentinels) shadow-only while its counters and rates are
enforced.

**MINERVA** (`sites/minerva/weather.yaml`): the Redis source enforces rain
(`enforce_rain: true`; counters `rain_wxt`/`rain_total` >= 0.1 mm in 600 s,
`max_step: 5`; `rain_intensity`/`hail_intensity` > 0 gated at humidity 75 %
or 3 polls; fault alarm after 7200 s below 40 %), with
`enforce_rain_values: false` so its MEarth 998 sentinel (`m_bolt`) stays
shadow-only. The ridge page (the same WXT510) and the cloud page's MEarth
998 sentinel, which legacy enforced as "much more reliable than wxt510Rain",
are shadow-only (JDE, 2026-10-31): reported as `would close`, never closing
the roof. Missing Redis rain data now makes that required source unknown
(unsafe), like any missing limited field.

The evidence (JDE 2026-11-23: enforce, with the gate, guard and alarm): a
replay of 11 years of the legacy weather log (2015-06 .. 2026-11, about 8.4
years of minute data, 1,054 rain episodes) and the 2-week shadow run
(2026-10-31 .. 11-14).

- Rain onset is often dry. In 156 night episodes (about 18 a year) the WXT
  caught rain while the humidity limit still allowed the roof open; in 98
  of them humidity never reached its close limit during the rain at all.
- Ungated intensity gave 152 dry night false triggers over the record and
  53 wind-driven ones; with the gate (75 %, 3 polls) 1 and 10. The cost: 33
  of the 1,054 episodes missed, all drizzle of 0.56 mm or less. The
  humidity level hardly matters between 70 and 85 %; the number of polls
  does. Wind does make dry ticks (about 12 times the calm rate above
  35 mph), but there is no gust gate: real monsoon cells arrive with gust
  fronts.
- The station sometimes restores an old counter value and then jumps back
  (+131 to +1547 mm in one poll; e.g. 2024-07-18 1865.77 -> 1683.57 ->
  back). That made 15 false 70-minute holds; `max_step: 5` removes all 15
  and loses no real detection. No sentinel values ever appeared in the
  counters; ordinary daily and yearly resets never faked rain.
- 2021-02-25 .. 03-01 the WXT counted about 170 mm over 2 days at 9-34 %
  humidity (a rain or humidity sensor fault); any counter rule holds the
  roof closed through that, hence the alarm.
- Night hours held by rain alone (humidity and wind would allow open):
  about 50-60 per year, almost all the intended hour after real rain.

### Redis sources

`type: redis`, `url: redis://host[:port]/db`. The client
(`robofast/resp.py`, about 100 lines of RESP2 over asyncio streams)
sends only `SELECT` and `MGET`, one connection per poll, and refuses any
other command by construction -- the bridge cannot write to the site's
Redis. A dependency (redis-py) would have brought a connection pool, retry
logic and a write API for two read commands; the small reader is easier to
bound (every call is under `timeout`; replies are size-capped) and to fake
in tests.

Options: `fields` (`{field: {key, time?, unit?, to?, missing_values?,
rain_values?}}`, the explicit key -> field mapping; `unit`/`to` convert, e.g.
`{unit: km/h, to: mph}`; a value in `missing_values` is unknown, one in
`rain_values` is unknown and says rain, under the source's `enforce_rain`), `time_key` (the reading's main timestamp key; unreadable = fetch
failed), `timestamps` (`{key: stale_after}` for other timestamp keys a field
names as its `time`), `time_format` (default `%Y-%m-%d %H:%M:%S`) and
`utc_offset_hours`.

## The Sun

`robofast/sun.py` uses astropy (`get_body("sun")` -> `AltAz` at the
site's `EarthLocation`), so the bridge's number agrees exactly with the same
calculation made elsewhere with the same parameters (JDE 2026-10-31). The
Sun source reports `altitude` (apparent, refracted) and
`altitude_geometric`.

**Refraction: on, for the site's air.** The Sun source's `pressure_hpa`
and `temperature_c` default to the International Standard Atmosphere at the
site's `elevation` (required when a Sun source is enabled): 764 hPa and
-0.1 degC at MINERVA's 2316 m. `pressure_hpa: 0` gives the geometric
altitude; setting both overrides the model. Legacy `site.sunalt` used an
`ephem.Observer` without setting `pressure`, so PyEphem refracted with its
sea-level defaults, 1010 mbar and 15 degC; robofast did the same until
2026-11-01. The change lowers the apparent Sun by 0.025 deg at +6 deg (the
MINERVA limit; about 6 s of time) and by at most 0.034 deg anywhere with
astropy's model (true refraction differs by ~0.1 deg at the horizon). With
PyEphem's numbers astropy agrees with PyEphem 4.2.1 within 0.002 deg from
+6 deg up; its refraction model is not meant for the horizon (0.04 deg
apart at +3.3 deg, 0.15 at +1, and below the horizon astropy keeps adding
~0.14-0.17 deg where PyEphem stops refracting).

**Offline.** Importing `robofast.sun` sets
`astropy.utils.iers.conf.auto_download = False` and `auto_max_age = None`:
astropy never downloads IERS or leap-second tables (a download could stall
or fail an evaluation) and accepts the bundled predictions however old
(UT1-UTC errors under a second move the Sun under 0.005 deg). A test runs it
with the network blocked, an empty astropy cache and a clock years past the
bundled tables.

## ObservingConditions

`conditions` maps ASCOM members to a source field and the field's unit; the
bridge converts to ASCOM units (degC, %, m/s, hPa, mm/h, deg). A member not
mapped is `NotImplemented`; a mapped member whose source is stale or whose
value is missing answers DriverException (0x500), never an old value.
`TimeSinceLastUpdate(<member>)` is the age of that member's data (its own
timestamp where it has one); `SensorDescription(<member>)` says where it
comes from.

## MINERVA notes

**Sources (JDE 2026-10-31).** The site Redis server is the required
primary: `starlord.sao.arizona.edu:6379`, no auth, **db 7** = current site
weather. db 8 is an older station last written 2024-06-21 and must not be
used (it would read stale, i.e. unknown). The ridge and cloud pages are
advisory backups. The SAO pages may be flaky; a reliability logger now
running at the site will tell; as advisory sources their failures no longer
close the roof (set `required: true` to change that).

**Redis db 7 mapping** (capture 2026-10-31 02:27 MST; its values match the
ridge page at the same moment, so it is the same WXT510 station):

| field | key | unit (as read -> as used) | notes |
|---|---|---|---|
| (time) | `time` | MST, UTC-7, no DST | main timestamp; `mjd` agrees |
| temperature | `temperature` | degC | |
| humidity | `humidity` | % | |
| dewpoint | `dew` | degC | |
| pressure | `pressure` | inHg | 22.69 = ridge `barometer` |
| wind, wind_gust | `wind`, `wind_gust` | km/h -> mph | see below |
| wind_direction | `wind_direction` | deg | |
| rain_wxt | `rain_current` | mm, cumulative | = ridge `wxt510Rain` |
| rain_total | `rain` | cumulative | = ridge `totalRain` |
| rain_intensity | `rain_intensity` | mm/h | rain rate (enforced, gated); served as RainRate |
| hail_intensity | `hail_intensity` | | rain rate (enforced, gated) |
| rain_duration, hail, hail_duration | same | cumulative | logged only |
| mearth | `m_bolt` (time `mbolt_time`) | degC | the MEarth cloud sensor (confirmed, JDE 2026-10-31); limit from `sky_limit`; -999.9 down, 998 rain |
| aurora | `aurora` | degC | the Aurora sensor (confirmed, JDE 2026-10-31); limits as the Aurora cloud column; -999.9 down; `a_sky` equalled it |
| boltwood | `boltwood` (time `boltwood_time`) | degC | read -0.0 (= "sensor down"); which sensor is unknown: logged only |
| sky_limit | `sky_limit` | degC | the FLWO observers' MEarth limit; dynamic limit, on |

**Wind units: km/h.** Converted to mph, Redis `wind`/`wind_gust` match the
ridge page's windSpeed/windGustSpeed (median ratio 1.00 over 17,572 minutes
of the 2026-10-31..11-14 shadow run).

**Cloud sensor sentinels.** As on the cloud page, -999.9 is "sensor down"
for MEarth and Aurora (MEarth read it from 2026-11-03 ~22 UTC; before this
it failed the sky limit instead of falling back to Aurora), and MEarth's
998 is its rain flag: a `rain_values` sentinel, shadow-only with the
source's `enforce_rain_values: false` (JDE 2026-10-31), never a sky value.

**The static cloud limits are uncalibrated on the Redis scale.** In the
shadow run the best nights read about -24 (MEarth) and -19 (Aurora), so the
legacy -40 / -32 are never reached. MEarth's static limit is only the
fallback when `sky_limit` is missing; calibrate both against the cloud page
side by side once its credentials exist.

**sky_limit.** Legacy `domeControl.py` fetched the FLWO 48" observers'
`me_sky_limit` (`getskylimit.sh`, ssh to flwo48) every 30 min, defaulting
to -38, and `oktoopen` applied it to the MEarth sensor only: close limit =
sky_limit, open limit = sky_limit - 2. Redis's `sky_limit` is that
setting. The config carries this as a dynamic limit on `mearth`, **enabled**
(JDE 2026-11-21, after the weather-shadow run: with it off the static -40
applied and the bridge never opened), read from Redis; legacy's ssh to
flwo48 is not ported. The observers set it from 0 ("don't block on cloud")
to -70/-75 ("don't open"), so its `range` [-100, 10] is only a garbage
guard. It applies to MEarth only, as legacy's did; Aurora keeps its static
limits.

The limits in `sites/minerva/weather.yaml` are ported from legacy
`minerva_library/env.py` (MinervaCollaboration/minerva-control). Units the
legacy code does not state were established as follows:

- **Ridge wind: mph** (legacy `plotweather.py` axis labels).
- **Ridge barometer: inHg.** 22.68 inHg = 768 hPa, the standard-atmosphere
  pressure at MINERVA's 2316 m; `plotweather.py` labels it "mbar", which
  cannot be right for that number. Served as Pressure in hPa.
- **Ridge temperatures: C**; humidity %; wxt510Rain mm (`plotweather.py`).
  **totalRain's unit is not established** (mm assumed).
- **Cloud page** times are MST (UTC-7, no DST); the 6/5/4-field layouts
  are legacy's; 0.0 and -999.9 mean "sensor down"; 998.0 from MEarth means
  rain (shadow only at MINERVA).

Legacy behaviour not ported: the snow/ice manual-inspection lockout
(`manualDecision.txt`, coldest-temperature tracking) and the per-enclosure
`sunOverride`/`cloudOverride` files. Legacy checked the cumulative rain
totals against 99999-style limits, which never trip; they are rain counters
here, with a new threshold to be tuned in shadow mode.
