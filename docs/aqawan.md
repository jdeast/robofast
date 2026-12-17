# The Aqawan enclosure: confirmed facts and policy

The Aqawan's Alpaca Dome server (`robofast/devices/aqawan_server.py`)
drives the enclosure's PAC controller. The wire protocol, and everything
about it that is still a guess, is described in the module docs of
`aqawan_pac.py` and `aqawan_sim.py`. This page records what the MINERVA team
has confirmed (JDE, 2026-10-31) and the policy built on it.

## Confirmed

- **Heartbeat timeout: 60 s.** The PAC closes on its own when the pings stop
  for 60 s, and refuses to open until they resume. The simulator defaults to
  60 s. The supervisor must ping at least four times per timeout (legacy:
  "ensure 4 heartbeats before timeout"), so `SafetyConfig` rejects a
  `heartbeat_interval` above `heartbeat_timeout / 4` and requires
  `heartbeat_timeout` whenever `heartbeat_interval` is set.
  `sites/minerva/aqawan1.json` pings every 10 s against 60 s.
- **Re-sending commands.** The legacy driver re-sent a command that got no
  reply "because it was necessary sometimes and didn't seem to hurt". The
  new client re-sends at most `max_attempts` times (3), only while nothing
  has come back, on the same connection, within one deadline. See the next
  section for why that is safe.
- **One PAC session at a time** (n20261213). MINERVA's Aqawan 2 PAC
  answered ever more slowly over four days, then stopped answering any
  command while still accepting connections. Each command that timed out
  had been dropped mid-reply, and the next one connected at once, so the
  PAC saw two sessions; legacy waited on one connection until the PAC
  answered. Now a caller still times out on time, but its exchange runs on
  (at most `drain_limit`) and the next command waits for it. `pac` settings:
  `min_gap` (s between exchanges), `reply_window` (a reply ended by silence
  is taken only this long after the send; legacy's window was 0.5 s) and
  `urgent_wait` (a close waits this long for a command in flight before
  cutting it off). All default to 0 (the old behaviour apart from the one
  session); MINERVA uses 1.0, 0.5 and 3.0.
- **Doors do not matter for observing.** `interlock_doors` defaults to none;
  the option stays for a site that wants it.
- **Fault is a separate axis from shutter position.** "Closed and fault" is
  a different state from "open and fault", and only the second is dangerous.

## Why re-sends are safe

Every command the server sends names an absolute target (`OPEN_SHUTTER_n`,
`CLOSE_SEQUENTIAL`, `CLOSE_SHUTTERS`, `STOP`, `LIGHTS_OFF`), is a query
(`STATUS`, `GET_FAULTS`, `GET_ERRORS`), restarts a timer (`HEARTBEAT`), or
clears latched faults or errors (`CLEAR_FAULTS`, `CLEAR_ERRORS`: a second
clear finds nothing left to clear).
A duplicate asks for what is already happening. That the PAC ignores such a
duplicate is assumed (not yet seen on hardware); the simulator does, and a
test checks that a duplicated open does not restart the shutter's travel.

The same holds one level up: a background `OPEN_SHUTTER_n` of the open
sequence that gets no reply at all (a lone PAC timeout) is not a failed open.
The server reads `STATUS` again (for up to `start_grace`), waits for a
shutter that started moving, and sends the command again to one that did not,
at most `open_command_retries` (2) times; only then is it `shutterError`
(n20261215: one 4 s timeout on Aqawan 1 cost a 30 min reopen backoff). A
shutter that faults or stops is a failure at once, and closing is untouched.

The one hazard: a slow PAC could execute a duplicate `OPEN_SHUTTER_n` after
a later close. That is no worse than any other unexpected motion. Once the
PAC has acknowledged the close (reports a shutter `CLOSING`), the server
reports the PAC's own state again, so the reopening shows up as opening and
the supervisor re-closes on its next poll. `RESET_PAC`, which is not
idempotent, is never re-sent (and the server never sends it).

## Faults

- `ShutterStatus` is the position: closed and faulted reads `shutterClosed`.
  A Fault or (critical) Error with a shutter open or part-way open reads
  `shutterError`.
  A shutter that is closing still reads `shutterClosing`; the supervisor
  re-commands a close that takes longer than its `shutter_timeout`.
- `Action("Faults")` is the read-only fault channel: JSON with `fault`,
  `error`, the PAC's fault and error text, and both shutter strings. The
  supervisor polls it each pass when `fault_action` is `"Faults"`. Any fault
  (or an unreadable channel) alarms once per change, revokes the lease and
  blocks opening. If the enclosure is not closed, a second, louder alarm is
  raised and the supervisor closes it. A fault while closed only alarms: no
  close is re-sent.
  The reply's `pac` carries the same STATUS's readings for telemetry
  (`temperatures` in C, keyed `panel_exhaust`, `encl`, `encl_exhaust`,
  `encl_intake`; `humidity`; `doors` `entry1`, `entry2`, `panel`; `fault`,
  `error`, `op_mode`, `lights_on`; and `age`, the reading's age in s). The
  supervisor shows them in `GET /status` as `pac`, and the sequencer
  publishes them as `enclosure.*` (docs/telemetry.md). They cost the PAC no
  extra request.
- `Action("ClearFaults", note)` sends `CLEAR_FAULTS` then `CLEAR_ERRORS`, is
  logged with the note, and is refused unless both shutters report
  `CLOSED`. It is privileged at the dome owner (`"Action:ClearFaults"` in
  `ENCLOSURE_MEMBERS`), so a sequencer cannot call it. An operator clears
  faults through the supervisor: `POST /faults/clear {"operator": ...,
  "reason": ...}` (the console's `clear_faults`).
- The fault channel also says `estop: true` when the PAC's fault or error
  text names an emergency stop (`Estop active`, `E-STOP`, `emergency stop`).

## Non-critical errors

Some PAC errors come from sensors that have been broken for years and
cannot be cleared. MINERVA's Aqawan 2 (2026-12-07) reports `Fault=FALSE`,
`Error=TRUE`, with `GET_ERRORS`:

```
Success=TRUE 2026/12/05,15:43:22, DUPS_TVS 2026/11/25,21:21:3521:21:35, SmokeAlarmPower 2026/11/25,21:21:35, PanelFansUnderSpd 2026/11/25,21:21:55, ...
```

and refuses `CLEAR_ERRORS` ("errors still present ... DUPS_TVS ...
SmokeAlarmPower"). JDE: robofast should operate under such errors. The
server's `noncritical_errors` lists the error names (the tokens of
`GET_ERRORS`) that do not stop operation:

```json
"noncritical_errors": ["SmokeAlarmPower", "PanelFansUnderSpd", "DUPS_TVS"]
```

While the PAC reports Error and every name in its `GET_ERRORS` text is
listed:

- `OpenShutter` is allowed, an open enclosure reads `shutterOpen` (not
  `shutterError`), and an open sequence carries on;
- `Action("Faults")` says `"errors_noncritical": true` and lists
  `"error_names"`; the supervisor does not count the error as a fault (no
  alarm, no lease revoked), logs it once per change and shows it as
  `enclosure_errors_noncritical` in `GET /status`;
- `ClearFaults` accepts a refused `CLEAR_ERRORS` when only listed errors
  are left (so clearing a real fault still works).

Everything else is critical, exactly as without the key:

| Case | Why |
|---|---|
| any name not in the list | a new or unknown error |
| no `GET_ERRORS` text (not read yet, or the read failed) | unknown |
| text older than `errors_max_age` (60 s) | stale; while the Error lasts it is re-read every `errors_refresh` (10 s), and freshly before each open |
| unparseable text (anything but `Success=TRUE`, dates, times and names) | unknown |
| a Fault, an E-stop, an emergency close latch | never ignorable; a listed name that mentions an E-stop is refused in the config |

So a new critical error appearing while open reads `shutterError` within
about `errors_refresh` plus one poll, and the supervisor closes as before.
The parsing is `parse_error_names` in `aqawan_server.py`; the simulator's
`set_errors(names, clearable=False)` models such errors.

## Routine fault clearing (legacy `CLEAR_FAULTS`)

Legacy MINERVA's dome daemon (`minerva_library/domeControl.py` in
MinervaCollaboration/minerva-control) sent `CLEAR_FAULTS` to each Aqawan's
PAC on every pass of its loop, which ran every 14 s (`sleeptime =
max(14.0 - elapsed, 0)`, "ensure 4 heartbeats before timeout"). If the
reply contained `Estop` it mailed once, "Aqawan ... Estop has been
pressed!", and when a later reply no longer did, "Estop has been
cleared." (A separate legacy script, `estop.py`, did the same every second
to drive the PAC's alert sounder.) It never sent `CLEAR_ERRORS` routinely.

Why robofast does it too: on 2026-12-05 an E-stop latched in MINERVA Aqawan
1's PAC. The E-stop itself was reset at the enclosure on 12-07, but the PAC
kept reporting the latched `Estop` fault until a `CLEAR_FAULTS` was sent by
hand on 12-08; it cleared at once and did not re-latch. Under legacy the
latch would have gone within one 14 s pass; robofast's supervisor treated
it as a fault (enclosure unsafe) for days, since automatic fault clearing
is off in an operator mode and never clears an E-stop anyway. JDE
(2026-12-08): make robofast match legacy.

The Aqawan server does it in its own loop (`clear_faults_interval`, default
14 s, legacy's period; `null` turns it off), like the legacy daemon, so it
runs whatever the supervisor does: any mode (robotic, attended,
engineering, shadow, an operator hold), with or without
`fault_auto_clear`, and even with no supervisor running. `CLEAR_FAULTS`
moves nothing, so it goes out whatever the shutters' state. Never
`CLEAR_ERRORS` (that stays `ClearFaults`' and `noncritical_errors`'
business), never `RESET_PAC`, never the emergency close latch, and never
anything that moves the roof. A read-only (shadow) server never sends it.

After each clear the server reads `STATUS` again and judges:

| After the clear | Then |
|---|---|
| the PAC had a Fault and it is gone | the latch was stale: logged once (`routine CLEAR_FAULTS cleared the PAC's latched fault (...)`), counted in the fault channel's `routine_clear` (`cleared`, `last_cleared`, `last_cleared_at`); the supervisor logs it and adds an `enclosure_routine_clear` timeline event. The enclosure operates again without an operator |
| the PAC refused (`Success=FALSE`), its reply names an E-stop (legacy's test), or `STATUS` still reports Fault | the fault *persists* (an E-stop still pressed): logged once per change, `routine_clear.persisting` names it, and the fault channel reports the fault (`estop: true` for an E-stop) until a later routine clear leaves none, even if `STATUS` drops the flag in between. `OpenShutter` is refused meanwhile |
| no Fault before or after | nothing logged |

A persisting E-stop stays critical: the supervisor raises one critical
alarm (`E-STOP reported by the enclosure ...: the enclosure's routine
CLEAR_FAULTS could not clear it, so it is still engaged`), the enclosure
stays closed, and nothing else clears it (the supervisor's automatic clear
never touches an E-stop, and the server refuses an automatic `ClearFaults`
while one is named). Once someone releases it at the enclosure, the next
routine clear clears the latch, and the supervisor logs `estop_cleared`.

The fault channel's `routine_clear` (only while the routine clear runs):

```json
"routine_clear": {"interval": 14.0, "cleared": 1, "last_cleared": "Faults=Estop",
                  "last_cleared_at": "2026-12-08T03:12:44+00:00", "persisting": null}
```

The simulator models both cases: `set_fault(text)` is a latched fault whose
cause is gone (`CLEAR_FAULTS` clears it; `SIM STALEESTOP`), and
`set_fault(text, clearable=False)` one whose cause persists (`SIM ESTOP`):
`CLEAR_FAULTS` answers `Success=FALSE, <text>`, or with
`clear_reply="accept"` `Success=TRUE` while the fault stays (what the real
PAC answers for a pressed E-stop is not known; the server handles both).

## Automatic fault clearing

JDE, 2026-10-31: "let's start there". The supervisor owns the policy, since
`ClearFaults` is privileged (`SafetyConfig.fault_auto_clear`, on in
`sites/minerva/aqawan1.json`):

| Rule | How |
|---|---|
| Only with both shutters confirmed closed | the fault channel's `shutters` are both `CLOSED` *and* `ShutterStatus` reads closed; the server refuses otherwise too. A fault with the enclosure open closes it first (above), and the clear comes after |
| Never an E-stop | `estop`, or fault text naming one: a **critical** alarm, no clear; an operator releases the E-stop (the routine `CLEAR_FAULTS` above then clears the latch). The server also refuses an automatic clear (note `auto: ...`) of an E-stop |
| Never an emergency close latch | an operator's own close (`docs/console.md`); only an operator releases it |
| Not before the fault text has arrived | so an E-stop can be recognised |
| At most once per hour | `fault_auto_clear_interval`, 3600 s; every automatic clear raises an alarm (`automatic fault clear #n ...`) and a `fault_auto_clear` timeline event |
| A recurrence needs an operator | the fault is back within the interval of an automatic clear (or still there `fault_auto_clear_settle`, 15 s, after it): automatic clearing **stops**, with a critical alarm, until an operator clears faults through the console |

The supervisor's `GET /status` lists the conditions that need an operator
now under `critical` (the console raises them as critical alarms) and the
policy's state under `fault_auto_clear` (`clears`, `last_ago`,
`stopped`).

## After STOP or an E-stop mid-travel

What the PAC reports for a shutter stopped part-way is not known yet (the
simulator says `STOPPED`). The server does not depend on it: any shutter
string it does not recognise is `shutterError`, and the raw string is logged
(once per distinct value) so the real one can be learned. After `AbortSlew`
the server re-reads `STATUS` and logs what the PAC reports.

## Read-only (shadow) server

`"read_only": true` in the server's config makes a shadow server for a PAC
that another controller owns, such as MINERVA's legacy dome daemon. It
sends only `STATUS`, `GET_FAULTS` and `GET_ERRORS`: the PAC client refuses
every other command before it reaches the wire (`PACReadOnly`), and the
server answers `OpenShutter`, `CloseShutter`, `AbortSlew`,
`Action("Heartbeat")` and `Action("ClearFaults")` with
`InvalidOperationException`. `ShutterStatus`, `Action("Status")`,
`Action("Faults")` and the fault texts work as usual. Set a long
`status_max_age` so the PAC sees few extra `STATUS` requests. A read-only
server cannot close the enclosure, so it refuses an `emergency_close`
entry, and a safety supervisor must never use it as its dome. The remote
config `sites/minerva/remote/aqawan1_shadow.json` is one;
[remote.md](remote.md) says when it may be started (whether the PAC
tolerates a second client is not yet known).
