# Recovery ladder and the PDU

When a telescope's device fails, the sequencer makes the telescope safe
(abort, park) and then, if the telescope has a `recovery` entry for that
device, climbs its **recovery ladder** (`robofast/recovery.py`) before
the usual backoff. It replaces legacy `cdk700.recover()`, `killPWI` /
`restartPWI` and `powercycle`, which were called ad hoc.

A device server that was **restarted** under a running robofast (it comes
back with `Connected` false and answers every request with NotConnected,
0x407) needs no rung: every `DeviceOwner` connects it again on the
NotConnected (`Connected` = true, then its `on_connect` hook, as for any
fresh connection) and sends the command once more, within the command's
timeout; so does the rehearsal's mount guard for its own requests. Before
this (night 2026-11-09/10) T2's restarted PWI server answered the
supervisor's `AtPark` with NotConnected for the rest of the night, and the
park-before-open check refused every lease: T1 sat idle. A client kept
without an owner (the guider's mount and rotator clients, the ADC's
telescope feed) does the same itself: an `AlpacaDevice` made with
`reconnect=True` sets `Connected` again on a NotConnected and resends the
request once. Before this (night 2026-12-16) a deploy restarted T1's and
T2's PWI servers after their guiders; every guider read and correction
failed "not connected", the guider ladder did not help, and both
telescopes were dropped for the night.

## The ladder

Per device (`telescope`, `camera`, `focuser`, `rotator`, `filterwheel`,
`guider`), the rungs listed in `steps`, in order:

1. `reconnect` -- drop the device's Alpaca client; the next command connects
   afresh (`DeviceOwner.reconnect`).
2. `restart` -- restart the vendor software with a hook: `{"command": [...]}`
   (must exit 0 within `step_timeout`; e.g. a service restart on the
   telescope's Windows PC over ssh) or `{"url": ..., "method": "POST"}`;
   then `settle` s (a telescope's default: 10 s, legacy `startPWI`) and
   reconnect (see "The restart hook").
3. `reenable` (telescope only; opt in by listing it) -- re-commutate a
   drive without cutting its power: see "Re-enabling the mount" below.
4. `home` (telescope only) -- if robofast's PWI server (docs/pwi.md) reports
   the mount not homed (`Action("Status")`: `homed`), its Alpaca `FindHome`
   (unparking first and parking again after, if it was parked), then wait
   until `Slewing` reads false; bounded by `home_timeout` (300 s) instead
   of `step_timeout`. If an axis drops during the home (or PWI loses the
   mount), the mount is brought up again once (`MountConnect` if needed,
   `MotorsEnable` with its retries) and `FindHome` sent again, with its own
   `home_timeout` (legacy `home()` did the same: "Motors no longer
   enabled; reinitializing. Commutation problem?"). The server homes only with `allow_find_home: true`
   in its config: otherwise (`CanFindHome` false, or `FindHome` answering
   NotImplemented) the rung is **skipped** -- logged and alarmed as
   unavailable, never counted as a recovery -- and so is it on a telescope
   that is not a PWI server or that reports itself homed.
5. `powercycle` -- `Action("PowerOff", "<switch>")` on the PDU's Alpaca
   Switch server (below), `off_time` s (default 60), `Action("PowerOn")`
   (sent whatever happens in between), `boot_time` s (default 60),
   reconnect. `"off_time": null` uses the PDU's own reboot instead
   (`Action("PowerCycle")`: an APC keeps the outlet off ~5-25 s); a PDU
   server whose reboot action is named differently: `powercycle.action`. A device that
   shares its power and USB with the mount says so (`requires_pwi_stop`,
   below). On the **telescope**, the outlet is the mount's own (MINERVA's
   `panel`): see "Power-cycling the mount" below -- the rung reconnects
   PWI to the mount and homes it, and counts only once it is homed.

On a telescope served by robofast's PWI server, `reconnect` and `restart`
(and the power cycle and home rungs) also bring the mount up, as legacy
`cdk700.initialize()` did: `Action("MountConnect")` if `Status` says PWI
is not connected, then `connect_settle` s; then, if **either** axis is
disabled, `Action("MotorsEnable")` and `enable_settle` s, and if an axis is
still disabled or reports a drive error, `Action("MotorsDisable")`,
`enable_retry_delay` s and `MotorsEnable` again, up to `enable_attempts`
times. Before each `MotorsEnable` the ladder waits for the PWI server's
`setmodel` to finish (`model_busy` in its Status, at most 60 s): commands
go one at a time, as legacy sent them.

### The mount's waits

PWI2 gives no feedback on a mount controller that is still booting or a
drive that is still commutating: it answers `connect` and `enable` at once
and acts later, or not at all. So the waits between the steps are **fixed
sleeps, slept in full** (JDE 2026-12-07); `Status` is read only after each,
to confirm what it did, and never shortens one. Each is a key of the
telescope's policy; the defaults are legacy MINERVA's
(`minerva_library/cdk700.py`, minerva-control 08b3811):

| key | default | when | legacy |
|---|---|---|---|
| `powercycle.off_time` | 60 s | the outlet off | `powercycle()`, line 2106 |
| `powercycle.boot_time` | 60 s | after power on | 30 s, line 2108 |
| `pwi_start.settle`, `restart.settle` | 10 s | after PWI is started | `startPWI()`, line 2166 |
| `connect_settle` | 10 s | after `MountConnect` | `initialize()`, line 227 |
| `enable_settle` | 5.25 s | after `MotorsEnable` | `initialize()`, line 234 |
| `enable_retry_delay` | 5 s | an enable that did not take, then again | `mountEnableMotors()`, line 841 |
| `enable_attempts` | 3 | `MotorsEnable` in a row | 2 per `initialize()`, 837-847 |
| `disable_settle` | 5 s | after `MotorsDisable` (`reenable`) | none (JDE's hand recovery) |
| `disconnect_settle` | 5 s | after `MountDisconnect` (`reenable`) | none (`shutdown()`, 2096-2098) |

After `connect_settle`, `Status` is polled until PWI reports the mount
connected, for at most `mount_connect_timeout` (120 s) more: a controller
still booting after its panel power cycle connects only after some
seconds (MINERVA T3/T4 2026-11-26).

Why: legacy took about 170 s from the panel's power on to `MotorsEnable`
(T2's logs, 2026-06-21..23: 30 s boot, 10 s after starting PWI, 10 s more
in `recover()` (line 1045), 10 s after connecting, each grown by
`extra_sleep` = 10 s per failure so far); robofast took about 30 s, and
sent `MotorsEnable` 7 s after `MountConnect` while the PWI server's
`setmodel` was still in flight (T2, 2026-12-04 03:15: an altitude drive
fault 29606, and the ladder gave up). The PDU's own reboot kept the panel
off ~25 s where legacy kept it off 60 s, and the Parker drive manual asks
for 1-2 min between power cycles. Legacy's growing `extra_sleep` is not
reproduced: the waits are fixed, and a site that needs longer sets them.

### Re-enabling the mount

On 2026-12-07 JDE recovered T2 (altitude drive fault 29606) by hand with
motors disable, mount disconnect, connect, motors enable, home; T3 (a flaky
azimuth commutation, "Timeout during phase 3") needed the same after a
panel power cycle. The `reenable` rung (list it before `home`) does that
without the power cycle. With PWI connected and an axis disabled or
reporting a drive error (otherwise it is **skipped**):

1. `AbortSlew`, and the mount must hold still (`fault_still_time`,
   `fault_still_deg`, as for the unparked panel cycle below), else the rung
   fails;
2. `Action("MotorsDisable")`, `disable_settle` s;
3. `Action("MountDisconnect")` (PWI2's `mount disconnect`, legacy
   `mountDisconnect`; the PWI server refuses it while the mount tracks or
   homes), `disconnect_settle` s;
4. `Action("MountConnect")`, `connect_settle` s, until connected;
5. `MotorsEnable` with its retries, as above.

It counts once the mount is usable (connected, both axes enabled, homed if
`steps` lists `home`; else `home` comes next).

A rehearsal's preflight (robofast/testing/rehearsal.py) admits a telescope
whose start-up check failed only if its ladder **recovered** it, not merely
because its devices answer again afterwards (a restarted PWI server answers
while its mount controller is still off).

A camera with a `cooling` entry (docs/cooling.md) has its cooler set again
by every rung that reconnects it -- the camera owner's `on_connect` hook
runs on each fresh connection -- because MINERVA T1's Andor ASCOM driver
switches its cooler off whenever it is connected again.

A cooled camera whose cooler is on but cannot bring the CCD to its setpoint
within the settle time (a **cooling fault**, docs/cooling.md, "A cooler
that cannot reach its setpoint"; MINERVA T4, 2026-11-27/28) climbs the
camera's ladder too. Each rung must then also see the CCD reach its
setpoint (the cooler set again, up to `recovery_settle_timeout`, default
the camera's `settle_timeout`; the rung's bound grows by that) before it
counts. An exhausted ladder (after its escalation) -- or no `camera` ladder
at all -- **disables the camera** for the night instead of giving up on the
telescope: no imaging on it, and it goes on feeding spectra.

After each rung the device must answer (`AtPark`, `CameraState`, `Position`
read within `verify_timeout`; the guider: `GET /status` answering and not
`failed`), else the next rung is tried. A PWI telescope
must also be usable: `Status` shows it connected with both axes enabled,
when its steps include `home`, homed, and no `clock_error` (PWI's own
clock wrong: its sidereal time is off, so the PWI server refuses RA/Dec
slews; MINERVA T1, night 2026-12-14/15, PWI2's Julian date 2**32 ms
behind; docs/pwi.md). A mount that answers but is not
usable fails the rung at once (no waiting out `verify_timeout`): after a
PWI restart the `restart` rung fails with "the mount is not homed" and
`home` comes next; a clock fault fails `reconnect` and is cleared by
`restart` (or a power cycle with `requires_pwi_stop`), which restarts PWI.
With no such rung the ladder is exhausted and escalated. Every rung is
bounded (`step_timeout` + `verify_timeout`) and raises an alarm (status
snapshot, console, notifier) saying what was tried and how it went.

**A rung that worked is provisional until the device proves itself**
(JDE 2026-12-26; MINERVA T4 n20261224/25: `reconnect` read a healthy
mount, the fault came back, and the same-error limit escalated before the
PWI restart rung ever ran). A device reporting itself working is not
proof; completing its next science step is: the telescope's slew to a
target, the camera's science frame read out, or an observation that ends
well (every device). Only that resets the ladder (event
`recovery_proven`, with the rungs climbed). Until then a repeat fault,
however much later, starts one rung above the last that worked; once
every rung has run and the device fails again before proving itself, the
ladder is exhausted at once (event `recovery_unproven`; the escalation
lists the whole climb) and the telescope sits out until let back in
(below), since it answers and its own check would let it straight back.
The ladder is also exhausted when every rung from where a climb started
failed or was refused. Two exceptions keep the time rule (a quiet
`escalate_window`, 1 h, resets the ladder; past the top rung the top rung
runs again, its guards `min_interval`, `max_powercycles` and
`max_failed_powercycles` the brake; MINERVA T4 2026-12-18, the guiders
2026-12-17): the **guider** (clouds look like a guider that stops guiding,
and nothing proves it under them) and robofast's **rechecks** of a
telescope already escalated (sitting out, or unparked while waiting for a
lease). An exhausted ladder is **escalated**
(below): an agent hook, if configured, may try to fix it, and a person is
always told. A telescope that is not brought back **sits out** (below,
"When recovery fails": `sitting_out`, reason "recovery ladder exhausted
(...); escalation: ..."): the other telescopes observe on, and robofast
checks it again at the next observation and lets it back in when the
check passes. A recovered device gets another try (provisionally:
above); the same error three times in a row escalates only when the
ladder did not bring the device back, or the device has no ladder (below),
and the telescope sits out until let back in.

Power cycling is guarded: at most `max_powercycles` (1) a night per device
(`null`: no nightly cap) and one per `min_interval` (1800 s) between ladder
climbs; only with the telescope parked
(`requires_parked`), the camera idle (`requires_camera_idle`) and, with
`camera_warm_above`, the CCD warmer than that -- the checks on the device
being cycled itself are skipped when it cannot answer. A camera that cannot
answer (disabled for the night after its own ladder failed, say) is not
exposing, so for another device's cycle (the telescope's panel) it counts
as idle: the cycle goes ahead and the ladder records
`recovery_cycle_camera_silent` ("camera not answering: treated as idle";
MINERVA T2, 2026-11-29: a dead camera had blocked the panel cycle of a
mount whose controller dropped). `camera_warm_above` is not loosened: with
it set, an unknown camera temperature still refuses another device's
cycle, so a cooled CCD on a shared outlet is never cut off cold. The PDU
server adds its own guards (below).

Power cycles that do not help are limited by how many failed **in a row**
rather than (or as well as) by a nightly cap (JDE 2026-12-05):

* `max_failed_powercycles` (default `null`: off): once this many power
  cycles of the device in a row did not bring it back (the rung's verify,
  and the cooling check for a camera, failed after the cycle), the
  `powercycle` rung refuses for the rest of the night ("N power cycles in a
  row did not bring it back") and the ladder goes on to its next step and
  escalation as for any refused rung. A cycle that does bring the device
  back resets the count to 0. The ladder records
  `recovery_powercycle_limit` and alarms ("no more power cycles tonight")
  when the limit is reached.
* `powercycle_attempts` (default 1): within one ladder climb, the
  `powercycle` rung cycles again right away (another `boot_time`, another
  verify) while the device does not come back, up to this many times.
  `min_interval` applies between climbs, not between these attempts; every
  other guard (parked, camera idle, `camera_warm_above`,
  `requires_pwi_stop`, `max_powercycles`, `max_failed_powercycles`, the PDU
  server's own) is checked again before each one, and each attempt counts
  towards `max_powercycles` and `max_failed_powercycles`. An attempt that
  fails before the PDU switched the outlet (a guard refused) ends the rung.
  Each attempt is a `recovery_powercycle` event with `attempt` and
  `attempts`; each that did not help is a `recovery_powercycle_failed`
  event with the count `in_a_row`.

For example, `"max_powercycles": null, "max_failed_powercycles": 3,
"powercycle_attempts": 3` cycles as often as the night needs while cycles
keep helping, and gives the device up (for power cycling) after three in a
row that did not.

**"A night" is the whole observing night, not one sequencer run.** The
night is several sequencer processes (`deploy/robofast-sequencer@.service`:
the evening calibrations, the night, its restarts after a crash, the
morning calibrations by `robofast-calibrations@.service`), and each starts
with a fresh ladder. The sequencer keeps the night's decisions in its
**night state file** (`night_state` in the enclosure config; default
`<sequencer name>-night-state.json` next to `status_file`;
`robofast/night_state.py`), written as each is made and read at the start
of every run of the same night:

* the power cycles per device (`max_powercycles` and `min_interval` count
  them all, whichever run made them), and the count of those in a row that
  did not bring the device back (`max_failed_powercycles`);
* a telescope that **sits out** still does (state `sitting_out`), and is
  checked at once in the new run (a relaunch is an observation boundary),
  unless only a readmit lets it back in (the same-kind rule: that holds
  across the runs); a telescope out for the rest of the night (`gave_up`:
  frames that could not be written, below) stays out until an operator's
  readmit;
* a camera **disabled** for the night stays disabled: the plan is told at
  the start, its cooler is not touched, and its cleanup does not fail the
  telescope when it does not answer;
* the incident numbers go on (`t2-camera-2` after the evening's
  `t2-camera-1`), and the agent runs (`max_per_night`) and the faults
  already escalated count across the runs.

The file names its night (the frames' night name, robofast/clock.py: a
night runs from noon to noon local time by default); another night's file
is ignored, so everything resets at the next night. Each run logs
`night_state` (what it found) and, per telescope it applies to,
`night_state_restored`. A restored decision does not make the run exit 3
("needs an operator"): the run that made it did. MINERVA dry run
2026-11-29: T2's camera ladder (reconnect, `powercycle` of `inst`) was
exhausted in the evening calibrations and the camera disabled for the
night; the morning calibrations, a new process, had forgotten it, tried the
camera again and power-cycled its outlet a second time that night.

A PWI that died or was restarted (MINERVA T1, 2026-11-06: Windows Task
Scheduler closed PWI2) is the ladder `["reconnect", "restart", "home"]`:
reconnect fails (PWI does not answer), the restart hook starts PWI again
and the rung reconnects PWI to the mount, the mount answers but is not
homed, `home` homes it, and the PWI server loads the M3 port's pointing
model again (`pointing_models`, docs/pwi.md).

```json
"recovery": {
  "camera": {
    "steps": ["reconnect", "restart", "powercycle"],
    "restart": {"command": ["ssh", "t1-pc", "restart-camera-service"], "settle": 10},
    "powercycle": {"pdu": "127.0.0.1:11120", "switch": 0, "boot_time": 60},
    "camera_warm_above": -5, "max_powercycles": 1, "min_interval": 1800
  },
  "telescope": {"steps": ["reconnect", "restart", "home"],
                "restart": {"command": ["..."], "settle": 5},
                "home_timeout": 300, "requires_parked": false}
}
```

### Outside a generation: a mount that cannot be parked

The ladder normally runs in a generation, after a device error. But the
supervisor grants no lease while a telescope is not parked, and a closed
enclosure has no generation: a mount that cannot be parked (PWI not
connected to it, a drive fault) would never meet its ladder. So when the
sequencer's park while waiting for a lease fails, it climbs that
telescope's ladder there and then, with grants of its own and the
enclosure closed -- the same rungs and guards (a power cycle still needs
what it always needs) -- and parks it again after a rung that worked. Still
not parked, it tries again at the next recheck (the ladder climbs); an
exhausted ladder is escalated as in a generation. n20261215: T4's PWI2 lost
the mount, its one park while waiting failed, and the enclosure waited
~10 h for a lease, with no rung ever run.

Likewise, when an operator releases a telescope from manual control
(docs/console.md) and its PWI server reports the mount not usable, that is
the telescope's error at once and its ladder runs.

A device whose ladder a config comments out on purpose (an entry named
`_<device>...`, e.g. T4's `_camera_skipped_dead_cooler`) is reported as
skipped in the config, not as missing.

## The guider

The guider (`robofast/guider/service.py` and its guide camera: MINERVA's
FAU cameras) is a device of the ladder. Any guider failure -- an
acquisition that times out (night1108: T2 gave up after three "not guiding
after 10 s" in a row, without trying anything), a guide camera that stops
answering, a guider that fails mid-observation and cannot be restarted on its
target (`guide_restarts`, sequencer module doc "Guiding lost"), or
`max_acquisition_failures` different targets in a row whose acquisitions
failed (each alone is the target's failure; in a row the guide camera may
be at fault: night 2026-12-17, T2's camera kept a 192 px window for
4.6 h) -- is the guider's, and
with a `guider` policy it climbs the guider's ladder before it counts
towards giving up, exactly as the other devices (a recovered guider gets
another try; an exhausted ladder gives the telescope up). The rungs,
after legacy `imager.recover()` (disconnect and reconnect; quit, then kill
MaxIm; power-cycle):

- `reconnect`: `POST /reconnect` to the guider service -- it stops
  guiding, closes the guide camera and opens it again, and connects its
  mount and sky-PA clients again;
- `restart`: the hook restarts what serves the camera -- for an Alpaca
  guide camera its driver (e.g. the ASCOM Remote server on the
  telescope's PC: the counterpart of legacy's MaxIm restart), or the
  guider service itself -- and must exit 0 once it answers; then
  `reconnect`;
- `powercycle`: the guide camera's PDU outlet.

```json
"guider": {
  "steps": ["reconnect", "restart", "powercycle"],
  "restart": {"command": ["ssh", "t2-pc", "restart-fau-camera"], "settle": 10},
  "powercycle": {"pdu": "127.0.0.1:11120", "switch": 4, "boot_time": 30,
                 "requires_pwi_stop": true,
                 "pwi_stop": {"command": ["ssh", "t2-pc", "stop-pwi"]},
                 "pwi_start": {"command": ["ssh", "t2-pc", "start-pwi"], "settle": 10}}
}
```

## Power and USB shared with the mount (`requires_pwi_stop`)

MINERVA's cameras share a power and USB "black box" with the mount:
legacy `imager.recover()` shut the telescope down and killed PWI before
it power-cycled a camera, and started PWI and initialized the telescope
after. robofast makes that an explicit option of a camera's (or the
guider's) `powercycle` rung, never hidden coupling:
`"requires_pwi_stop": true` with `pwi_stop` and `pwi_start` hooks (the
`restart` hook's contract: `pwi_start` exits 0 once PWI answers). It needs
`requires_parked` (the default): the rung refuses unless the telescope is
parked -- except the telescope's own outlet on a mount stopped on a drive
fault: PWI connected and reporting an axis disabled, and the mount, after
the ladder's `AbortSlew`, not tracking and within `fault_still_deg`
(0.05 deg) on both axes over `fault_still_time` (5 s). The cycle is what
clears such a fault, and a fault during the ladder's own home leaves the
mount unhomed and so unparkable (MINERVA T3, 2026-11-26: "Automatic
commutation: Too many trials during phase 3"). The event
`recovery_cycle_unparked` records why. Also the telescope's own outlet when PWI answers but
cannot connect to the mount's controller, `MountConnect` included (`mount_connect_timeout`):
nothing drives the mount, and only its power brings the controller back (MINERVA T4,
2026-11-26: the ACR controller dropped off the network with the mount unparked). robofast's
PWI server reads a PWI2 whose own clock has stood still for `pwi_frozen_after` (30 s) as not
connected: PWI2 keeps answering with its last status, `connected` included, after it loses
the controller. It then runs `pwi_stop`, cycles the outlet, waits `boot_time`, and
runs `pwi_start` -- also when the cycle failed -- then brings the mount
back as the telescope's ladder would (reconnect, `MountConnect`,
`MotorsEnable`, `home` if the PWI server allows it), and reconnects the
camera. A mount that does not come back is alarmed
(`recovery_mount_after_cycle`) and left to the telescope's own ladder at
its next command. On the `telescope` policy itself it is the panel
cycle's PWI stop and start (next section).

## Power-cycling the mount

A power cycle of the telescope's own outlet (MINERVA's `panel`: the
mount controller, and on T2 the Apogee filter wheel too) cuts the mount.
The controller comes back disconnected, with its motors disabled and its
encoders lost (both axes read about 0 deg until a home). The telescope's
`powercycle` rung therefore, after the guards (parked, the camera idle,
the rate limits):

1. with `requires_pwi_stop` (legacy stopped PWI before cycling the panel
   and started it after: MINERVA T1 and T2), runs `pwi_stop`;
2. power-cycles the outlet (off, `off_time`, on) and waits `boot_time`;
3. runs `pwi_start` (also when the cycle failed) and waits its `settle`;
4. reconnects, `Action("MountConnect")`, `connect_settle`,
   `Action("MotorsEnable")` with its retries (above);
5. **homes** the mount (as the `home` rung: `FindHome`, until it stops);
6. counts as recovered only when `Status` shows the mount connected,
   enabled **and homed** -- whether or not `steps` lists `home`. A PWI
   server that may not home (`allow_find_home` false) fails the rung: an
   unhomed mount cannot observe.

So the order is always powercycle, then home, even in the usual ladder
`["reconnect", "restart", "home", "powercycle"]` (whose `home` rung, before
the cycle, fails at once on a mount PWI cannot drive -- "cannot home: PWI is
not connected to the mount" -- without unparking it, so the cycle's
`requires_parked` still holds). Its bound is `step_timeout` (the hooks)
plus `off_time`, `boot_time`, twice `home_timeout` and twice the time the
mount's waits may take, plus `verify_timeout`.

The PWI server must not let its altitude limit watch stop the home of an
unhomed mount (its encoders read 0 deg, "below the horizon"): that is the
server's job (docs/pwi.md).

A camera's rung on its own outlet (MINERVA's `inst`) is the camera alone:
no `requires_pwi_stop`, the mount is not touched.

**MINERVA.** `sites/minerva/remote/t1_recovery.example.json` and
`t2_recovery.example.json`: telescope `reconnect`, `reenable`, `restart`,
`home`, `powercycle` (panel, switch 1 of `t1_pdu.json`/`t2_pdu.json`, with
`requires_pwi_stop`, `off_time` 60, `boot_time` 60, `powercycle_attempts`
2; `connect_settle` 10); camera `reconnect`, `powercycle` (inst, switch 2,
`camera_warm_above` -5 C). Their hooks are the site deployment's.
`tests/core/test_powercycle_recovery.py` replays T2's 2026-11-09 failure
(the mount controller dropped off the network) on simulators.

## When recovery fails: sitting out, and letting a telescope back in

JDE's rules (2026-12-18):

* A telescope that excludes itself for the whole night is a failure: if it
  is not the hardware, it is a bug in robofast. While the ladder may take a
  while, a telescope may sit a spectrum out rather than hold the others
  out, but it must be ready to come back with the next observation.
* **Three consecutive errors of the same kind escalate** to the agent or a
  person, and the telescope **sits out until let back in**.

So no ladder, escalation or error count drops a telescope for the night.
What happens instead:

**Sitting out.** A telescope sits out (event `sitting_out`, an alarm; the
status snapshot's state `sitting_out`, with `sitting_out` saying why) when
its device's ladder is exhausted and the escalation did not bring it back
(no agent, the agent declined, timed out, or robofast's own check after it
failed), or after the same error three times in a row (below). It leaves
its observation (a spectrum is taken with the telescopes that are left:
the leader's spectrum sit-out path), it is out of the plan, and it holds
nobody's enclosure open: when no telescope is left usable the generation
ends and the enclosure closes, but the sequencer keeps running until the
plan has nothing more (dawn), checking the telescopes that sit out, and
asks for a lease again as soon as one rejoins. (A run whose telescopes all
sit out with only dark work left for them -- a calibration run -- ends,
`sitting_out_dark_only`; the next run of the night checks them again.)

**Checked again at each observation.** Unless only a readmit may let it
back (below), a telescope that sits out is checked whenever another
telescope ends an observation (at most every `sit_out_min_gap`, 60 s) and
at least every `sit_out_recheck` (900 s) while nothing happens (the
enclosure closed, every other telescope idle or out): the plan first
(nothing more for it tonight: it is finished), then the cheap check --
the failed device's ladder **verify** (a fresh connection, a read; a PWI
mount connected, enabled, homed, its clock right), robofast's own check as
after an agent's retry. Pass: it **rejoins** (event `rejoined`), its
error counts and its ladder start again from the first rung, and it takes
the next observation the plan gives it. Fail: its ladder is climbed again
(at most every `sit_out_recheck`), within all the ladder's own guards
(`min_interval`, `max_powercycles`, `max_failed_powercycles`): the guards
are the brake, never a decision for the night. A climb that works lets it
rejoin; one that does not opens no new incident (the person was told
already) and the telescope sits on until the next check.

**Three of the same kind: until let back in.** `max_consecutive_errors`
(3) counts errors **of the same kind** in a row: the same fault signature
(`robofast.escalation.fault_signature`: the error text with its numbers
blanked; e.g. "the mount froze", whatever its coordinates). An
observation that ends well clears the count, and errors of different kinds
only back off (`error_backoff`) one after another. The third error of the
same kind in a row opens an incident (when the ladder could not bring the
device back, or there is no ladder for that device) and escalates: the agent, if one
is configured and its limits allow, and always one summary for a person
(the incident's `repeat` is true). The telescope then sits out **until let
back in**, and there is no automatic check: this is a fault that a rung
"fixes" without fixing (a mount that answers again after a power cycle and
freezes again), and robofast's own check would let it straight back.

An error that its ladder **recovered** never makes the third (JDE
2026-12-26): a rung that worked is provisional, and a repeat before the
device proves itself climbs on to the next rung and, with none left, is
escalated as above (until let back in, too). The count would otherwise cut
the ladder short (T4 n20261224/25). The guider's ladder keeps its time
rule (clouds look like a guider that stops guiding, "not guiding after
60 s", the guider ladder brings it back each time, and nobody could let
the telescope back in from under clouds: the fault nights' invariant I16,
clouds never put a telescope out). A guider error the ladder could not
recover counts as any other.

It is let back in by:

1. the agent's **retry** (it exits 0) and robofast's own check of the
   device passing; or
2. an operator's **readmit**: the console's *readmit* button on the
   telescope (`POST /console/api/readmit` with `telescope` and a reason),
   or `python -m robofast.console.hold DIR readmit T1 --operator NAME
   --reason TEXT`. The telescope is then checked at once (the verify,
   then its ladder) and rejoins when the check passes: an operator's word
   lets it be checked, it does not skip the check.

`escalate.max_per_night` and the "same fault came back" rule limit **agent
runs** only, never the telescope's return: with no agent run, only an
operator's readmit lets a telescope out on the same-kind rule back in.
This is the conservative reading of "until let back in": a person (or the
agent, by asking for a retry) decides. After an exhausted ladder without
the same-kind rule (say a mount that froze once, its ladder used up) the
automatic check at the next observation applies.

**Out for the rest of the night** (`gave_up`, event `giving_up`) is kept
only for what no check can clear: frames that cannot be written
(`FrameWriteFailed`: never observe on while frames are lost) and a
telescope task that would not stop on a preemption (`_PreemptStuck`). An
operator's readmit clears those too, once they are fixed. A camera
disabled for the night after a cooling fault (`camera_disabled`) is not
the telescope: it observes on with what needs no camera (spectra).

Before 2026-12-18 an exhausted ladder, an escalation that did not help, or
any three errors in a row dropped the telescope for the night, and a
relaunch of the sequencer restored that: MINERVA T4 (2026-12-18 07:38 UTC)
and the guiders (2026-12-17) sat out the rest of a night after one
exhausted climb (one with no rung tried at all: fixed in the ladder, above).
`tests/core/test_fault_nights.py` (seeded nights) and
`tests/core/test_sitting_out.py` hold the regressions.

## Escalation: an agent, then a person

The ladder's last step (`robofast/escalation.py`). When every rung has
failed, the sequencer opens an **incident** for the device:

1. With an `agent` hook configured (and the rate limits below allowing),
   it runs the hook **in the background**. The failing telescope is out of
   the plan meanwhile (snapshot state `escalated`; it waits like a
   telescope in an error backoff) and the other telescopes observe on --
   nothing waits for the agent. Its bound is `agent.timeout` (default
   1800 s); past it the hook's whole process group gets SIGTERM, then
   SIGKILL. If the hook exits 0, robofast **checks the device itself**
   (a fresh connection; the rung's own check: the device answers and a PWI
   mount is usable) -- the agent's word is never taken. Verified: the
   telescope rejoins the night (its ladder starts from the first rung
   again); anything else: it **sits out** ("When recovery fails", below).
2. **Always**, the incident ends with **one summary for a person**: the
   error, every rung tried and how it went, the agent's own summary (or
   "no agent configured", "timed out after ... s", "not run: ..."), and
   the outcome -- *recovered* (the telescope rejoins) or *sitting out, the
   others observe on* (*until let back in* for the same-kind rule). It is in the sequencer's status snapshot
   (`telescopes.<t>.incidents`), which the observer console shows as an
   alarm (the summary as its detail; level `critical` when dropped,
   `alarm` when recovered) and the alarm notifier sends like any other
   (docs/notifier.md): **one path**, no second way to page. Each
   incident's alarm text is its own (`t1 camera incident 1 (<UTC>): ...`),
   so the notifier sends it once; the agent starting is an event on the
   console, not a page.

Many hardware faults cannot be fixed remotely, by an agent or a person
(a dead power supply, a cable, a seized motor): the telescope sitting out
while the others observe on stays the fallback.

**Rate limits.** At most `max_per_night` (2) agent runs per device per
night (every run of the night: the night state file, above). A fault that comes back
after the agent "fixed" it (the same device and error, numbers ignored)
is not given to the agent again: the telescope sits out and the summary
says so. These limit agent runs only, never the telescope's return.
Each incident gets one summary; the notifier deduplicates by alarm id and
its own per-sink rate limits still apply.

```json
"recovery": {
  "escalate": {
    "agent": {"command": ["/usr/local/bin/robofast-agent-hook"], "timeout": 2700},
    "max_per_night": 2,
    "safe": ["The telescope's PC may be rebooted: nothing else runs on it."]
  },
  "camera": {"steps": ["reconnect", "restart", "powercycle"], "...": "..."},
  "telescope": {"steps": ["reconnect", "restart", "home"], "...": "...",
                "escalate": {"max_per_night": 1}}
}
```

`escalate` at the top of a telescope's `recovery` applies to all its
devices; a device's own `escalate` is merged over it.

**Skipping the agent.** The agent step is optional. With no `agent` (or
no `escalate` at all) there is none; `"agent": false` -- or the shorthand
`"escalate": false` -- skips it explicitly, for a telescope (at the top
of its `recovery`) or for one device of a telescope that has a hook (in
that device's entry). A site that wants no agent anywhere simply
configures none. Either way an exhausted ladder goes straight to the
person: the telescope sits out and the summary says
"Agent: no agent configured" or "Agent: skipped by the config
(escalate.agent: false)".

```json
"recovery": {
  "escalate": {"agent": {"command": ["/usr/local/bin/robofast-agent-hook"]}},
  "camera": {"steps": ["reconnect", "restart"], "...": "...", "escalate": {"agent": false}},
  "telescope": {"steps": ["reconnect", "restart", "home"], "...": "..."}
}
``` Keys: `agent` (`command`: argv, no
shell, `command[0]` an absolute path; `timeout` s; `env`: extra
environment; or `false`: skipped), `max_per_night` (2), `log_entries` (200: timeline entries
in the context), `safe` (site lines added to what the agent is told is
safe), `summary_max` (4000 characters), `workdir` (where the hook's
temporary directory is made; default the system's). Without `escalate`
there is no agent, and the person is told at once.

The rehearsal (`robofast.testing.rehearsal`) refuses an `agent`: it
would act outside the rehearsal's guards. An exhausted ladder there
still gets its summary.

### The agent hook

The hook lives with the site's deployment, **outside this repository**,
with whatever hosts and credentials it needs. Its contract:

- **Input.** A JSON context on **stdin** and in the file
  `$ROBOFAST_ESCALATION_CONTEXT` (mode 600, in a private temporary
  directory that is also the hook's working directory and is deleted
  after it exits): `incident`, `time`, `sequencer`, `telescope`,
  `device`, `device_name`, `error`, `tried` (`[{"rung", "outcome"}]`),
  `other_telescopes`, `timeout`, `safe` (what it may and may not do:
  robofast's lines -- the failing telescope is out of the plan and gets
  only reads until the hook exits; never command the other telescopes,
  the enclosure, the safety supervisor, the weather station or another
  device's outlet; do not move the telescope unless a site line allows
  it; when unsure, change nothing -- then the site's `safe` lines),
  `contract`, `timeline` (the telescope's recent commands and events) and
  `status` (the sequencer's status snapshot). Also in the environment:
  `ROBOFAST_ESCALATION_TELESCOPE`, `_DEVICE`, `_SUMMARY`; the rest is the
  sequencer's own environment plus `agent.env`.
- **What it may do.** Try a fix by its own means (restart a service on
  the telescope's PC, reconnect a driver, read logs ...) within `safe`.
- **Exit status.** 0: the device should be retried (robofast verifies it);
  anything else: it could not fix it. Past `timeout` it is killed, with
  its process group.
- **Summary.** A short human-readable summary -- the diagnosis, what it
  did, the result -- written to `$ROBOFAST_ESCALATION_SUMMARY`, or else
  its stdout (the last `summary_max` characters). It goes to a person
  verbatim: no secrets.

An example hook that runs a headless coding agent with a diagnosis
prompt (here Claude Code's non-interactive mode; any agent CLI that takes
a prompt and can be limited to a set of tools works the same way):

```bash
#!/bin/bash
# /usr/local/bin/robofast-agent-hook -- site deployment, not in robofast.
set -u
ctx="$ROBOFAST_ESCALATION_CONTEXT"
prompt="You are the on-call engineer for a robotic telescope. robofast's
recovery ladder failed for $(jq -r '.telescope + " " + .device' "$ctx").
The incident (error, every rung tried, recent log, status) is in $ctx;
read it, and obey its \"safe\" list exactly. Diagnose the fault using
the site's runbook (/etc/robofast/runbook.md) and the read-only tools you
have. If, and only if, the runbook's restart procedure for this device
applies, run it. Then write to $ROBOFAST_ESCALATION_SUMMARY a summary for
the observer (at most 20 lines): DIAGNOSIS, WHAT I DID, RESULT. Last line
exactly RETRY if the device should be tried again, else GIVE-UP."
claude -p "$prompt" \
  --allowedTools "Read,Bash(/usr/local/bin/site-restart-camera-service:*),Bash(jq:*)" \
  --max-turns 40 >/dev/null 2>&1
tail -n 1 "$ROBOFAST_ESCALATION_SUMMARY" 2>/dev/null | grep -qx RETRY
```

The agent's tools are the site's choice: give it the narrowest set that
can fix the faults the runbook covers (here one site restart script), and
nothing that moves hardware, opens the enclosure or switches a PDU. Its
API key comes from the sequencer's environment (e.g. a systemd
`LoadCredential=` file the hook reads), never from robofast's config.

## The restart hook

`restart.command` is run as given (no shell), with `step_timeout` as its
bound. The contract:

- it restarts the vendor software (for a PWI telescope: PWI on the
  telescope's PC) and **exits 0 only once that software answers again**
  (for PWI2: `GET /?cmd=getsystem` on its port returns a status); any
  other exit, or no exit within `step_timeout`, fails the rung;
- it does nothing else: connecting PWI to the mount, enabling, homing and
  the pointing model are robofast's (the rungs above and the PWI server);
- its output (the last 300 characters) goes into the rung's
  `recovery_restart` event; it must not print secrets.

Site hooks (MINERVA's goes through the site gateway to the telescope's
Windows PC: `taskkill` of `PWI.exe` and `ComACRServer.exe`, then
`schtasks /Run` of the PWI task, then poll the HTTP API) live in the
site's deployment, outside this repository, with their host names and
credentials. `tests/e2e/pwi2_restart.py` is the hook the tests use: it
restarts a PWI2 simulator process.

The spectrograph has a restart hook of its own, with the same contract:
the enclosure config's `spectrograph.restart` restarts the spectrograph
PC's server when the sequencer's recovery check finds it unreachable (at
most `max_restarts` a night, `min_interval` apart, counted in the night
state; exhausted, a critical `spectrograph_restart_exhausted` asks a
person). docs/kiwispec.md, "Restarting the spectrograph PC's server".

## In the rehearsal

`python -m robofast.testing.rehearsal --recovery t1=t1-recovery.json`
(one per real telescope; the JSON is a `recovery` entry as above, a
`guider` policy included) gives the night's
sequencer that ladder, exactly as in production; the rehearsal's mount
guard forwards to that telescope what the ladder sends (`Action("Status")`,
`MountConnect`, `MotorsEnable`, `FindHome`) and still never a real `Park`
or `Unpark`. At the preflight a real telescope whose endpoints fail gets
its ladder once (through a guard of its own) and is read again: still
failing, it is **dropped** (a WARNING; a problem in the evaluation and the
summary) and the night goes on with the other telescopes. The rehearsal
refuses when a telescope without a recovery policy fails, or when no real
telescope is left.

**A `powercycle` rung switches a real outlet** (JDE 2026-11-10: MINERVA
T1's and T2's `panel` and `inst`). The rehearsal starts no PDU server:
the policy's `powercycle.pdu` is a PDU server the operator started with
`--hardware` (next section), and without one the rung fails (connection
refused) and the ladder escalates. Every guard holds: `requires_parked`
(in the rehearsal "parked" is the mount guard's park: robofast's `Park`
stopped the real mount where it is, tracking off -- it is not at its
park position; at the preflight the guard's park is sent before a ladder
that can power-cycle), the camera idle, `camera_warm_above`,
`max_powercycles`, `min_interval`, and the PDU server's own `cycle`
outlets and `min_cycle_interval`. After a mount cycle the guard forwards
`MountConnect`, `MotorsEnable` and `FindHome` (recorded in the summary's
"recovery commands to real mounts"). The rehearsal logs a warning for
every policy that may power-cycle.

### Running the PDU servers

One PDU server per telescope, each behind an SNMP relay and a tunnel
(docs/remote.md; `sites/minerva/remote/t1_pdu.json`, `t2_pdu.json`):

```
# on the site gateway (user processes; each relays to one PDU and nothing else)
python snmp_relay.py --listen 127.0.0.1:7236 --target <T1 pdu address>:161
python snmp_relay.py --listen 127.0.0.1:7237 --target <T2 pdu address>:161
# here: the tunnels (local 7161 -> T1's relay, 7162 -> T2's)
ssh -N -L 7161:127.0.0.1:7236 -L 7162:127.0.0.1:7237 <gateway>
# read first: every outlet, and a write that switches nothing
robofast-pdu-server --config sites/minerva/remote/t1_pdu.json --hardware --check-write 3
robofast-pdu-server --config sites/minerva/remote/t2_pdu.json --hardware --check-write 3
# then the servers (Alpaca on 127.0.0.1:11131 and :11132), for the night
robofast-pdu-server --config sites/minerva/remote/t1_pdu.json --hardware
robofast-pdu-server --config sites/minerva/remote/t2_pdu.json --hardware
```

The SNMP communities are in `~/.config/robofast/pdu-t1.credentials.json`
and `pdu-t2.credentials.json` (mode 600). Only `panel` and `inst` can be
switched or cycled; the PCs, heaters, network and everything else are
read-only. A recovery policy's `powercycle.pdu` names the server
(`127.0.0.1:11131` for T1, `:11132` for T2) and its `switch` the outlet by
its place in the config (`1` panel, `2` inst).

## The PDU server

`python -m robofast.devices.pdu_server --config pdu.json [--hardware | --simulate]`
is an Alpaca **Switch** (ISwitchV2; ConformU-clean in CI,
`scripts/conformu_pdu.py`) for an APC switched PDU over SNMP
(`robofast/devices/snmp.py`: a small v1/v2c GET/SET client, no
dependency; `apc_pdu.py`: PowerNet-MIB `sPDUOutletCtl`, as legacy
`minerva_library/pdu.py`).

- `--status` prints the PDU and every outlet, `--check-write N` also sets
  outlet N to its own state (proves write access, switches nothing), then
  both exit. An APC drops a SET it will not accept without answering, so
  "reads work, SET times out" means the write community is wrong or
  read-only, or the PDU refuses writes while someone is logged in to its
  web or console interface (APC community access "Write"; "Write+" does
  not); the check says so.
- A PDU behind an SSH tunnel: `"relay": true` and `scripts/snmp_relay.py`
  on a site host (docs/remote.md).

- Only outlets listed in the config are switches. `writable: true` lets
  them be switched; anything the safety path needs (the enclosure
  controller, the weather station, the network, the supervisor's computer)
  is listed `writable: false` or not at all: `CanWrite` false, `SetSwitch`
  refused.
- `Action("PowerCycle", id)` only for `cycle: true` outlets, at most once
  per `min_cycle_interval` s each; `Action("Status")` lists every outlet.
- `Action("PowerOff", id)` and `Action("PowerOn", id)`: the same cycle in
  two steps, so the caller chooses how long the outlet stays off (the
  ladder's `off_time`). Only for `cycle: true` outlets; `PowerOff` counts
  as the cycle for `min_cycle_interval`; an outlet switched off so is
  switched on by the server itself `max_off_time` s (default 300) later if
  no `PowerOn` came.
- SNMP communities come only from `credentials`, a JSON file
  `{"read": ..., "write": ...}` readable by its owner alone (mode 600);
  never in the config, never logged.
- The PDU must be a verified simulator unless the config says
  `allow_hardware: true` **and** the command line passes `--hardware`
  ([the hardware gate](design.md#the-hardware-gate)).
  `--simulate` runs a simulated PDU (`APCPDUSim`) on loopback.

```json
{"name": "pdu-aqawan1", "listen": "127.0.0.1:11120",
 "pdu": {"host": "<pdu address>", "port": 161, "timeout": 2, "retries": 2},
 "credentials": "/etc/robofast/pdu-aqawan1.credentials.json",
 "allow_hardware": true,
 "outlets": [
   {"outlet": 3, "name": "t1 camera", "writable": true, "cycle": true},
   {"outlet": 8, "name": "aqawan PAC", "writable": false}],
 "min_cycle_interval": 1800}
```

The outlet map of MINERVA's PDUs is to be taken from the legacy
`pdu_*.ini` files and confirmed on site before `allow_hardware` is set.

## Tests

`tests/core/test_escalation.py` (an agent that fixes the device -- it
rejoins while the other telescope observed on, and the person gets the
summary; one that fails, one that exits 0 without fixing it -- robofast's
own check drops it; one that hangs -- killed with its process group at its
timeout; no agent configured; the agent skipped by config (`"agent":
false`, `"escalate": false`); the same fault again and `max_per_night`;
the hook's input, environment and summary; the config merge and its
refusals; the incident as one console alarm);
`tests/core/test_pwi_recovery.py` (the `home` rung and the PWI reconnect
on a PWI2 simulator, a skipped `home`, `pointing_models`, the guard and
the rehearsal's preflight: recovered, dropped, refused);
`tests/e2e/test_rehearsal_recovery.py` (a PWI2 simulator killed mid-night
and brought back by the restart hook, reconnect, home and its model; a
telescope dropped at the preflight while the other observes the night);
`tests/core/test_pdu.py` (BER round trip, client vs simulator incl. wrong
and read-only communities, credentials file mode, the hardware gate, the
Alpaca server incl. protected outlets and the cycle rate limit, a silent
PDU); `tests/core/test_recovery.py` (each rung, escalation and
exhaustion, the power-cycle guards, step bounds, a cycle through the real
server and simulator, `requires_pwi_stop`, the guider's ladder on a
simulated guider service, and the sequencer recovering one telescope or
giving up on it while the other observes on);
`tests/core/test_mount_reenable.py` (the mount's waits and the `reenable`
rung: a drive fault 29606 on the first enable recovered without a power
cycle; T2's 2026-12-04 enable too soon after the connect, replayed on a
virtual clock with the gaps asserted; one axis disabled; an axis lost
mid-home; `off_time` through the PDU server; and a seeded night,
`-m fault_nights`, with T2's drive faulting mid-night);
`tests/core/test_powercycle_recovery.py` (a PWI2 simulator whose mount
controller drops, as T2's did on 2026-11-09: reconnect, restart and home
fail, the `panel` cycle through the PDU server on its simulator with
`t2_pdu.json`'s outlets brings the controller back, PWI reconnects and
homes, recovered; the guards still refuse an unparked mount; a wedged
camera recovered by its `inst` cycle without touching the mount; the
MINERVA example policies; the rehearsal accepting a `powercycle` policy).
