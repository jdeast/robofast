"""One asyncio sequencer per enclosure, driving one or more telescopes.

Each "generation" of observing runs like this::

    lease = await supervisor.request_open(...)     # waits for safe + hold
    grants for this generation only, per telescope (telescope, camera)
    task  = observe every telescope                # one asyncio task; inside
                                                   # it, a TaskGroup with one
                                                   # task per telescope
    wait for: task finishes  OR  lease revoked
    on revoke: 1. revoke this generation's grants   (fence: nothing more is sent)
               2. task.cancel()
               3. wait (bounded) for the task to acknowledge by finishing;
                  if it does not, quarantine: never release the lease, so the
                  supervisor will not reopen and no new generation starts
    cleanup with *fresh* grants: abort every exposure, park every telescope
            (bounded, all in parallel)
    lease.release()                                # only now can a new lease exist

The sequencer never touches the enclosure: it has no dome grant at all. It
only learns "open" from ``lease.wait_open()`` and "stop" from
``lease.revoked``. Its ``supervisor`` is a :class:`LeaseSource`: the
in-process :class:`SafetySupervisor`, or a
:class:`~robofast.lease_client.RemoteSupervisor` for one in another
process (whose leases revoke themselves if the supervisor cannot be reached).

Several telescopes (design.md 3.5)
----------------------------------
An enclosure has one lease and one sequencer; each of its telescopes is a
:class:`TelescopeUnit` (a telescope and its camera) with its own grants and
its own task. Each telescope asks the :class:`~robofast.plan.PlanProvider`
for its next observation whenever it is free, so every choice is made from
scratch (never resume a stale action).

**One telescope's error is not the others' problem.** A telescope task
catches its own errors (a device error, a timeout, a refused slew, a bug):
it aborts its exposure and parks (bounded), then backs off for
``error_backoff`` while the others keep observing; after
``max_consecutive_errors`` errors of the same kind in a row it escalates
and **sits out** until let back in (below, "Sitting out") and the rest
carry on. A telescope waiting out its backoff keeps the
generation going (``backoff_keeps_open``, legacy: the roof stayed open);
only when no telescope is working or backing off does the generation end,
so the lease is released and the enclosure closes. A dead camera cannot
cycle the enclosure open and shut: it sits out (below). With ``backoff_keeps_open``
false the generation ends when none is working, and a telescope still
waiting out a backoff then waits a full ``error_backoff`` with the
enclosure closed before the next lease. The night ends when every telescope has
finished its plan or is out for the rest of the night (below); a telescope
sitting out keeps the sequencer running, checking it, with the enclosure
closed while nobody is usable.

Sitting out
-----------
JDE 2026-12-18: a telescope that excludes itself for the whole night is a
failure (if not the hardware's, robofast's bug); it may sit an observation
out while its ladder works, and must be ready for the next one. Three
errors of the same kind in a row escalate, and it sits out until let back
in. docs/recovery.md, "When recovery fails", is the full rule; in short:

* An exhausted ladder that the escalation did not fix: the telescope
  **sits out** (``sitting_out``, an alarm). It is out of the plan and holds
  no generation (so no enclosure) open. At every other telescope's
  observation end (at most every ``sit_out_min_gap`` s) and at least
  every ``sit_out_recheck`` s it is checked: the plan (nothing more:
  finished), then its failed device's ladder verify; pass: it
  **rejoins** (``rejoined``); fail: its ladder again, at most every
  ``sit_out_recheck`` s, within the ladder's guards.
* The same error (:func:`~robofast.escalation.fault_signature`)
  ``max_consecutive_errors`` times in a row (an error its ladder recovered
  never makes the last: that is provisional, and a repeat before a science
  step proves the device climbs on; JDE 2026-12-26), or a ladder exhausted
  by a device that failed again before proving itself after every rung
  (robofast/recovery.py): an incident (``repeat``),
  the agent if allowed, a summary for a person; it sits out with
  ``readmit_required``: no automatic check, only the agent's retry
  (verified) or an operator's :meth:`Sequencer.readmit` (the console's
  ``readmit``; then checked at once) lets it back.
* Out for the rest of the night (``gave_up``) only for what no check can
  clear: frames that cannot be written, a telescope task that would not
  stop on a preemption. An operator's readmit clears it.

While no telescope is usable the enclosure stays closed (no light work is
asked for); as soon as one rejoins, the closed phase finds its light work
and a lease is asked for again. A run whose telescopes all sit out with
only dark work left for them (a calibration run) ends
(``sitting_out_dark_only``); the next run of the night checks them again.

**What a telescope cannot do is not its error.** An observation that needs
something this telescope lacks -- a moving target on a mount that cannot
set tracking rates, a filter, M3 port, lamp or guider it does not have --
raises :class:`Unsupported` (one path per feature: the device says so,
nothing works around it). That is a property of the (observation,
telescope) pair, not a fault: the observation is reported ``unsupported``
(with the reason, to a plan that has ``unsupported(telescope, obs,
reason)``), the telescope is made ready for its next target as after a
preemption (exposure, slew, guider, lamps, ADC stopped; no park), its
error count is untouched, there is no backoff, and it asks the plan for its
next observation at once. The plan must not hand the same observation to
the same telescope again (the dispatch scheduler offers it to the others,
and refuses it if none can); if it does, the repeat counts as an error of
that telescope, so a plan that ignores ``unsupported`` cannot spin. Where a
capability can be read from the device the plan is told before the first
observation (``set_capabilities(telescope, {...})``: ``tracking_rates``,
the mount's ``CanSetRightAscensionRate`` and ``CanSetDeclinationRate``), so
it can avoid asking at all; the runtime :class:`Unsupported` stays the
backstop.

Before any slew the telescope task asks the :class:`SlewGuard` (default:
allow everything). MEarth North's collision checker will be one; a refused
slew counts as that telescope's error. Parking is never vetted: it is the
safe move, and cleanup must always be able to make it.

Preempting one telescope (targets of opportunity, design.md 3.7.1)
-------------------------------------------------------------------
:meth:`Sequencer.preempt` asks one telescope to drop its current
observation so that its next one (asked of the plan as usual) can be a ToO.
The plan calls it (``set_preempt_callback``); an operator API could too. It
touches only that telescope: no other telescope, no lease, no fence. Each
observation runs as its own child task of the telescope task, so it can be
cancelled alone. The policies:

* ``next`` -- nothing is interrupted; an idle telescope (one waiting out an
  :class:`~robofast.plan.Idle`) is woken to ask the plan again;
* ``now-after-readout`` -- stop at the next exposure boundary: an exposure
  in progress finishes and is read out (and counted), then the observation
  stops; if no exposure is in progress (slewing, settling), it stops at once;
* ``now`` -- stop at once: cancel the observation task, then abort the
  exposure (if the camera is not idle) and any slew.

A stopped observation is reported ``interrupted``, so the plan re-queues it.
The telescope is never parked by a preemption: the next target is a slew
away. The stop is bounded: if the observation task does not finish within
``cancel_ack_timeout`` of being cancelled, that telescope's grants are
revoked (fencing it alone) and it gives up for the night (an alarm).

**Safety wins.** A preemption is refused unless a generation is running
with its lease unrevoked. If the lease is revoked while a preemption is
being carried out, the generation's fence makes the preemption's own abort
commands fail with :class:`GrantRevoked`, the generation cancel reaches the
telescope task, and the generation's cleanup (abort and park, with fresh
grants) runs exactly as without the preemption.

Idle telescopes release the enclosure
-------------------------------------
A telescope whose plan answers :class:`~robofast.plan.Idle` stops
tracking and stays where it is, with the enclosure open: for a short wait
(a target about to rise, a gap between visits) that is cheaper than closing
and reopening, and an idle telescope cannot track into a limit. Once *every*
telescope still working in the generation has been idle for
``idle_release_after`` (default 15 min), the generation ends cleanly: the
telescopes leave it, the usual cleanup parks them, the lease is released
and the supervisor closes. The sequencer then waits in its closed phase.

The closed phase (no lease)
---------------------------
Before every lease the sequencer asks the plan what each telescope would do
now -- ``plan.peek(telescope)`` if the plan has it (no state changes), else
``next_observation``, whose answer is then held as that telescope's next
observation -- and:

* if any telescope has light work, it requests a lease (the supervisor's
  reopen hold applies as usual);
* else, if some telescope has dark frames (``light=False``: biases, darks),
  it takes them with the enclosure closed, in a *closed generation*: grants
  and telescope tasks as usual, but no lease; a telescope leaves it as soon
  as its next observation is not a dark frame, and the cleanup at its end
  is the usual one;
* else, if every telescope is idle, it waits (the shortest ``Idle``, or
  until :meth:`Sequencer.preempt` wakes a telescope, e.g. for a ToO) and asks
  again;
* when no telescope has anything more tonight, :meth:`Sequencer.run`
  returns.

A lease request waits as long as the supervisor refuses (unsafe weather, a
latched fault, a mode that never opens). Meanwhile the plan is asked again
every ``lease_wait_recheck`` (60 s; a ``lease_waiting`` event each time); as
soon as no telescope has light work (the night is over, or only dark frames
or idle waits are left), the request is withdrawn (``lease_request_withdrawn``)
and the closed phase takes over: a night refused every lease still ends at
the plan's end, cleanly (a closed-roof rehearsal on real hardware waited for
a lease for 34 h, so the night never ended and its morning calibrations
never ran).

The supervisor grants no lease while any of its telescopes is not
``AtPark``, and the sequencer parks only in a generation's cleanup. So at
each recheck it also reads ``AtPark`` of its telescopes and parks any it
finds not parked (``park_while_waiting``), with a grant of its own, once
per telescope per wait (a park that fails is logged, not retried in a
loop): active ones out of any backoff, held ones (a console pause or stop)
too, never one under an operator's manual control. A held telescope is
parked because it blocks the lease for the whole enclosure as much as any,
and parked is its safe state with the roof closed: the cleanup of a
generation parks held telescopes too, and ``resume`` unparks it as usual.
Night 2026-12-14/15: a telescope homed by hand (left at home, not parked)
kept the roof closed for 28 min of dark time, the sequencer logging
``lease_waiting``, until a person parked it.

A telescope that cannot be parked there (its park fails: PWI not connected
to the mount, a drive fault) gets its telescope recovery ladder at once,
with grants of its own and the enclosure closed -- the rungs and guards it
has in a generation (docs/recovery.md) -- and is parked again after a rung
that worked; while it is still not parked the next recheck tries again (the
ladder climbs), and an exhausted ladder is escalated as in a generation (an
agent, else the telescope gives up). Without it no ladder could ever run:
the ladder runs in a generation, a generation needs a lease, and no lease
is granted until the telescope is parked (n20261215: T4's PWI2 lost the
mount, its one park while waiting failed, and the enclosure waited ~10 h).

Dark frames that a plan hands out during an open generation are taken
there (the enclosure is open for another telescope's light work anyway).

Filters and M3 ports
--------------------
An observation may name a ``filter`` and a ``port``. The filter is looked up
in the telescope's filter wheel's ``Names`` and the wheel moved to it (bounded
by ``filter_timeout``); the port is selected with the telescope's Alpaca
``Action(port_action, port)`` (PWI4-based CDK700s; bounded by
``port_timeout``). A telescope without a filter wheel, or without a
``port_action``, reports an observation that names one ``unsupported``
(not an error of that telescope: see "Several telescopes"), so nothing is
ever observed through the wrong filter or port.

A spectrum never names a port (its light reaches the fiber through the
telescope's own fiber port). A telescope with a ``spectrum_port``
(:class:`TelescopeUnit`; the enclosure config's ``telescopes.<name>.spectrum_port``)
selects that port the same way, before the slew, for every spectrum it
leads or joins, so an imaging visit that left the M3 on the imager port
cannot leave the next spectrum without its guide camera and fiber
(MINERVA's FAU port; mixed imaging and spectra on one telescope). The
pointing model is then that port's. ``spectrum_port`` needs a
``port_action``. Without it the M3 stays where it is for spectra.

Saving images
-------------
With an :class:`~robofast.imaging.Imaging` (``imaging=``), every frame
is saved: telescope telemetry is read into the value registry right after
``StartExposure``; once ``ImageReady``, the camera's state is read and the
image downloaded (still counted as "exposing", so a ``now-after-readout``
preemption waits for the download too), then queued for the telescope's
background writer, which overlaps the next exposure. An observation is
reported ``complete`` only once its frames are on disk, with their paths
(the plan's ``report(..., files=...)``). If a frame cannot be written, that
telescope gives up for the night (an alarm); the others observe on. See
:mod:`robofast.imaging`.

Telemetry between events
------------------------
The frame pipeline reads the mount, focuser and rotator only when a light
exposure starts. :meth:`Sequencer.publish_pwi_status` (a background task of
the sequencer service, beside the registry's
:class:`~robofast.registry.Telemetry`) reads each telescope's PWI
``Action("Status")`` every ``pwi_status_interval`` (15 s; 0: off), whether
the telescope is idle, slewing or guiding, and publishes ``tel.alt``,
``tel.az``, ``tel.tracking``, ``mount.alt_rms_error_arcsec``,
``mount.azm_rms_error_arcsec`` (PWI2), ``focuser.position``,
``rotator.pwi_mechanical`` and ``ota.*`` (docs/telemetry.md), with the
FITS keywords the frame pipeline gives the same values (none for the
rest: headers do not change). It is a read on
its own *passive* grant on the telescope's owner (robofast.owner; no lease
is needed to read, and none is taken): it never commands, and it never
changes the device's state -- a read that times out or fails does not drop
the owner's driver or reconnect anything (on site PWI2 stalls around
focuser moves; a reconnect mid-observation for a telemetry read is not
acceptable), and while the owner has no connected driver the round is
skipped rather than connecting. It also skips a round while the owner has
a command queued or running, so it does not delay the observing task's
commands (one that arrives during the read waits for it, at most
``pwi_status_timeout``). A telescope without the action (not robofast's
PWI server) is not read. After a failure that telescope backs off: the
wait doubles, up to 120 s, and is back to the interval after a read that
works (:func:`pwi_backoff`). A failure is logged at most once a minute per
telescope and changes nothing else.

Camera cooling
--------------
A telescope with a ``cooling`` entry (:class:`~robofast.cooling.CameraCooling`;
docs/cooling.md) has its camera kept at its setpoint: the cooler is set
whenever the camera's owner connects it afresh (its ``on_connect`` hook:
startup, which touches each cooled camera once the mode lets the sequencer
command, a timeout, every recovery rung) and, found off before an exposure,
turned back on (rate-limited, an alarm). Light frames wait for the CCD to
settle, but never past ``settle_timeout`` after the cooler was set; then
they go ahead with a warning and ``COOLOK = F`` in the header.

Spectra (fiber-fed, several telescopes)
---------------------------------------
With a ``spectrograph`` (the enclosure's spectrograph service, a
:class:`SpectrographHook` built by its instrument type: e.g.
:class:`~robofast.devices.kiwispec_service.KiwiSpecRemote`), an
observation of ``kind="spectrum"`` is one or more spectra of its target,
fed by the telescopes of ``obs.spectrum["feed"]`` (docs/rv_night.md). Each
of them, in its own telescope task, slews to the target, locates the fiber
with the backlight (``locate_fiber``; one telescope at a time, since the
backlight lights the whole bundle; on failure it guides on the configured
fiber position, as legacy did) and starts guiding. The *leader* (the
telescope the plan gave the spectrum to; ``obs.spectrum["leader"]``, or the
first to start it) opens a session; the others (members) join it once they
are guiding. The leader waits until every expected member is guiding -- or
``spectrum_ready_timeout``, then starts with those that are (a member that
is late does not join a spectrum already exposing; past the timeout it
waits on, up to ``spectrum_partner_wait`` from its readiness, for a member
still preparing the spectrum -- slewing, focusing, acquiring -- and never
for one whose observation of it has ended) -- and asks the
spectrograph for each frame (``expose``: the telescopes feeding it, and
the instrument's own parameters, ``obs.spectrum["params"]`` -- KiwiSpec's
``iodine``, and ``target_counts`` for exposure-meter termination with
``exptime`` the maximum). Never without guiding: a spectrum starts only
with at least one telescope guiding on the fiber. A member waits for the
leader to open the spectrum in the same way: ``spectrum_ready_timeout``,
or up to ``spectrum_partner_wait`` while the leader is still preparing it,
and not at all once the leader's observation has ended without it
(``spectrum_missed``, ``why="leader_failed"``). MINERVA n20261213: one
telescope's 6-13 min autofocus made the other leave after 5 min, four
times, and a spectrum then had one telescope's light.

While it exposes, every feeding telescope checks its guider and its mount
every ``spectrum_check_interval``. One that fails **drops out** (it is made
safe and backs off as after any error; a dropped leader keeps running the
exposures and its error is handled once the spectrum ends): the spectrum
goes on with the rest and its record says who dropped and why. If every
telescope drops out, the observation fails; an exposure that has run
``spectrum_keep_after`` is stopped and kept (read out, ``ended_by`` stop),
a shorter one aborted. A check that fails *transiently* (a read that times out, a device
server's 0x502, a transport error: :mod:`robofast.transient`) is ridden
through for ``spectrum_grace`` (60 s) from the first such failure
(``spectrum_blip`` and ``spectrum_blip_over`` events) before the telescope
drops out: a network blip of a few seconds must not cost a 30 min
spectrum (MINERVA 2026-12-11). Only the leader's report changes the plan's request; a member's
report only ends its part.

**Guiding lost.** A guider rides through a lost star by itself (``lost``,
``acquiring``: its own re-acquisition, docs/guider.md). One that gives up
in the middle of an observation (``failed``, or stopped on its own) is not
the end of it: the telescope starts its guider again on the same target
(``guide_lost``, then ``guide_restarted`` or ``guide_restart_failed``
events), before its next exposure, or at once during a spectrum, where it
stays in the feed while it acquires (as during its guider's own
re-acquisition; the spectrum's record counts the restarts in
``guide_restarts``). It does not count as guiding the spectrum, though: no
frame starts while every telescope of the feed is restarting, and an
exposure whose every telescope has dropped out or is restarting is
stopped (kept past ``spectrum_keep_after``) or aborted, as when the whole
feed drops out -- a spectrum never exposes on nobody's guiding. Only
``guide_restarts`` failed restarts in a row
(a restart that guides for less than ``guide_restart_hold`` before the
guider gives up again counts as failed) make it the telescope's error
(it drops out of the spectrum, is made safe and backs off, as before);
the observation's own limits -- its exposures,
the spectrum's end, the sun, safety -- end it as ever (JDE 2026-12-15: "we
shouldn't just give up, we should restart the acquisition").

Each spectrum's metadata -- the telescopes, each one's guide statistics,
the exposure meter's flux-weighted midpoint, the target's astrometry, the
site, and the BJD_TDB and barycentric correction at the midpoint -- goes to
a sidecar file (:class:`~robofast.spectra.SpectrumRecorder`); the raw
FITS file on the spectrograph PC is never rewritten.

``kind="spectrograph_calibration"`` observations (``light=False``: biases,
darks, and any lamp frames the spectrograph has; MINERVA's KiwiSpec has
none) are one ``POST /calibrate`` job, taken like dark frames in the closed
phase with the enclosure closed.

**Cleanup aborts the spectrum first.** Every cleanup (lease revoked,
generation over, sequencer stopping) aborts a spectrograph job this
sequencer started (bounded; :meth:`KiwiSpecRemote.abort` never raises),
aborts the cameras and stops the guiders and slews in parallel, and parks
only once the spectrograph's abort has ended or ``spectrograph_abort_wait``
has passed. The generation's fence also stops any new spectrograph job.
A preempted leader (policy ``now``) aborts its spectrum; a preempted member
just drops out.

Spectrograph health
-------------------
A spectrum the spectrograph cannot take is never the telescope's error (no
park, no backoff, no give-up count): :class:`SpectrographBusy` (another job
holds it -- the other enclosure's, after the service's bounded queue wait)
is reported ``interrupted`` and nothing is counted; :class:`SpectrographFault`
(refused, failed, overran, or not answering) is reported ``interrupted`` to
a plan that has ``set_spectrograph_available`` (else ``failed``) and
counted. After ``spectrograph_max_failures`` faults in a row the
spectrograph is marked down (``spectrograph_down``, critical; the status
snapshot's ``spectrograph.down``), the plan is told, and spectrum and
spectrograph-calibration observations are not tried (no slew, no new
fault: ``spectrograph_skipped``); imaging goes on. A plan that is told gets
them back (``interrupted``) and holds them until the spectrograph is up; a
fixed list (a calibration or static plan: no ``set_spectrograph_available``)
gets them ``unsupported``, so the telescope goes on with the rest of its
list and a calibration run ends. MINERVA dry run 2026-12-04: the morning
calibrations' spectrograph calibration, reported ``failed`` to the
calibration plan, went back to the front of its queue and was handed out
again at once, about every 0.5 ms for two hours (a 13 GB log, then the
kernel killed the night for its memory). While down its status is checked every
``spectrograph_recovery_interval``; a passing check (with
``spectrograph_auto_recover``) or the operator's :meth:`Sequencer.clear_spectrograph`
marks it up. docs/rv_night.md.

A target that fails at once
---------------------------
No plan can spin a telescope on one target: after
``target_quick_failures`` (3) tries of the same target in a row that ended
with no frame (failed or interrupted) within ``target_retry_window`` (60 s),
the telescope holds (``target_hold``, a warning; still in the generation,
nothing parked) for ``target_retry_backoff`` (30 s) before it asks the plan
again, doubling with each hold in a row up to ``target_retry_max`` (600 s).
A frame taken, a completed observation, or another target resets it. A
preemption, or the spectrograph coming back up, ends a hold early.

The restart rung (``spectrograph_restart``, the enclosure config's
``spectrograph.restart``; :class:`SpectrographRestart`): a failed check
whose status says the spectrograph PC's server is unreachable
(``server_unreachable``: every read of it failed at the transport, while
the spectrograph service itself answers) runs the site's restart hook
(:func:`robofast.recovery.run_hook`; it must kill the hung server and start
it, and exit 0 only once it listens again), waits ``settle`` and checks
again at once; a passing check marks the spectrograph up as above. Never for
an alarm the server reports (a pressure out of range, ``i2stage_get_pos:
fail``), never while the spectrograph is busy or a job is running (another
enclosure's), at most ``max_restarts`` a night (kept in the night state,
below) and ``min_interval`` s apart. Each restart is a
``spectrograph_restart`` event (``ok``, ``output`` or ``error``); with the
restarts used up and the server still unreachable ``min_interval`` after
the last, ``spectrograph_restart_exhausted`` (critical, once: a person must
restart it), and the checks go on. MINERVA 2026-12-03/04: the legacy server hung
in a site network outage (its process alive, every command reset), three
spectra failed, and only a person could bring it back. docs/kiwispec.md.

A camera that cannot reach its setpoint
---------------------------------------
A cooled camera (docs/cooling.md) whose cooler is on but whose CCD is still
warmer than its setpoint (beyond ``tolerance``) ``settle_timeout`` after the
cooler was set raises :class:`~robofast.cooling.CoolingFault` before the
exposure: the observation fails and the telescope is made safe (parked) as
after any error, then the **camera's** recovery ladder is climbed
(docs/recovery.md), each rung followed by setting the cooler again and
waiting for the CCD to reach its setpoint (``recovery_settle_timeout``).
Recovered: the camera stays in. Exhausted (escalated as any exhausted
ladder: an agent, if configured, and one summary for a person), or no
camera ladder at all: the camera is **disabled** for the night
(``camera_disabled``, critical, an alarm; the status snapshot's
``camera_disabled``), not the telescope. A plan with
``set_camera_available(telescope, available, reason)`` (the dispatch
scheduler) is told and no longer hands that telescope anything that needs
its camera; any such observation that still comes (kinds whose
``camera`` is True, or any exposure on it) is reported ``unsupported``.
Spectra (and spectrograph calibrations) need only the guide camera and the
spectrograph, so the telescope goes on feeding them. Every telescope is
told its camera is available at the start of the night. A disabled camera
is not exposing for robofast: its cleanup (``_make_ready`` after an
``unsupported``, a generation's cleanup) tries to abort it, but a camera
that does not answer is no error of the telescope's (MINERVA dry run
2026-11-29: the calibration plan's next dark on T2, unsupported, then made
the telescope "fail" on its silent camera, climb the camera's ladder again
and give up).

The night's decisions
---------------------
A night is several sequencer runs (deploy/robofast-sequencer@.service: the
evening calibrations, the night, a restart after a crash, the morning
calibrations), each a new :class:`Sequencer`. With a ``night_state``
(:class:`~robofast.night_state.NightState`; the service's ``night_state``
file), what one run decided for the night holds in the next: a telescope
that sits out still does (checked at once, unless it waits for a
readmit), one out for the rest of the night stays out, a disabled camera
stays disabled (the plan is
told at the start; its cooler is not touched), the recovery ladders' power
cycles count towards ``max_powercycles``, ``min_interval`` and
``max_failed_powercycles`` (and the
incidents and escalation agent runs towards theirs, the spectrograph's
restarts towards ``max_restarts``) across the runs. A run
reads it at its start (``night_state_restored`` per telescope it applies to)
and writes it as each decision is made. Another night's file is ignored:
everything resets at the next night (the night rule of the frames).
:attr:`Sequencer.needs_operator` counts only this run's own decisions: a
restored one was reported by the run that made it (and stays in the status
snapshot: ``gave_up``, ``camera_disabled``). MINERVA dry run 2026-11-29: T2's
camera, disabled in the evening calibrations after its one allowed power
cycle, was tried again in the morning calibrations, and its outlet cycled
a second time.

Config-defined sequences
------------------------
An observation of ``kind="sequence"`` runs one of the enclosure config's
``sequences`` (``sequences=``, from
:func:`robofast.sequences.sequences_from_config`; docs/sequences.md):
checked against the devices first (reads only), then its steps through the
generation's grants, then its cleanup, always -- every lamp it switched on
off at once, the rest (the calibration stage out, ...) with grants of its
own, in the background after a cancellation, waited for by the
generation's cleanup before it parks. Its ``light`` is its definition's.

Operator park
-------------
:meth:`Sequencer.request_park` (the observer console's ``park``, through
:class:`~robofast.console.hold.OperatorHold`, which also holds the
telescope and stops its observation) parks one telescope as soon as it is
idle, with its own grant: guider stopped, slew aborted, ``Park``. Never the
roof, the lease or another telescope. A telescope not observing in a
generation (the enclosure closed, a closed generation it is not in, a
backoff) is not taken for parked: its ``AtPark`` is read in the background,
with a grant of its own, and if it is not parked it is parked (``Park``,
then ``AtPark``, each bounded by ``park_timeout``; ``operator_parked``,
``moved`` saying whether it had to). Never one under an operator's manual
control.

Night names and time stamps
---------------------------
``clock`` (:mod:`robofast.clock`; default the host's) is the time of
every night name and stamp the sequencer makes: ``DATE-CMD`` and the frame's
night, the frame pipeline's ``DATE`` and index, the spectrum's ``night``
(sent to the spectrograph, which names the raw file with it) and sidecar,
the autofocus results.

Starting up after a crash
-------------------------
The sequencer's ``name`` is its lease holder identity: stable across
restarts, one per enclosure. Before its first lease, :meth:`Sequencer.run`

1. waits while a *live* lease of this holder is outstanding (a crashed
   predecessor's, until it lapses; or a twin's -- see below), since cleaning
   up under it would disturb it;
2. cleans up every telescope (abort the exposure, park), as after any
   generation, and aborts a spectrum it finds running for its telescopes --
   always, because even with no lease outstanding a crash can
   leave a telescope unparked, and the supervisor grants nothing until all
   are parked;
3. if the predecessor's lease is still outstanding (revoked, unreleased),
   asks the supervisor to release it (``recover``); the supervisor refuses
   until the enclosure is confirmed closed, so this retries.

Two processes with the same name (a twin) are a deployment error that the
process manager prevents (one systemd unit per enclosure); the protocol stays
safe if it happens: a live lease is never recovered, recovery is idempotent
(the second ``recover`` is a no-op), and the supervisor's one-lease rule
means the twins take turns, each generation ending with its own cleanup.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from robofast import pointmodel, sky
from robofast.adc import ADCSwitches
from robofast.alpaca_client import InvalidOperationException
from robofast.autofocus import (
    FOCUS_CONTEXT,
    Autofocus,
    AutofocusSetup,
    FocusModel,
    FocusStore,
    ValueGuards,
    publish_result,
    term_source,
)
from robofast.camera_state import CAMERA_IDLE, image_ready
from robofast.cancel import shielded, stop_task, stop_tasks
from robofast.clock import Clock, NightRule, real_clock
from robofast.cooling import (
    COOLING_FAULT,
    CameraCooling,
    CoolingStatus,
    is_cooling_fault,
)
from robofast.escalation import DEFAULT_SAFE, AgentResult, Incident, fault_signature, run_agent
from robofast.focus_predict import POLICIES as FOCUS_POLICIES
from robofast.focus_predict import FauFocusPredictor, FocusDriftMonitor, SigmaModel
from robofast.guider.base import AcquisitionFailed, GuiderError
from robofast.imagebytes import ImageArray, fits_order
from robofast.imaging import FrameWriteFailed, Imaging, PendingFrame
from robofast.instruments import SpectrographBusy, SpectrographError, SpectrographFault
from robofast.kinds import OBSERVATION_KINDS, KindRun
from robofast.lamps import LampSetup, lamps_off, switch_status
from robofast.modes import ModeGate
from robofast.night_state import NightState
from robofast.orbit import Orbit
from robofast.owner import (
    DeviceError,
    DeviceOwner,
    Grant,
    GrantRevoked,
    NotConnectedYet,
    Unsupported,
)
from robofast.plan import Idle, Observation, PlanProvider, as_plan
from robofast.pointmodel import PointingCorrector
from robofast.recovery import VERIFY as VERIFY_MEMBER
from robofast.recovery import MountAccess, RecoveryLadder, RecoveryResult, run_hook
from robofast.registry import ValueRegistry
from robofast.rotator_home_guard import RotatorHomeGuard
from robofast.rotcal import RotatorSetup
from robofast.safety import LeaseRevoked, OpenLease, RecoveryRefused, SafetySupervisor
from robofast.skyflats import FlatConfig
from robofast.spectra import SpectrumRecorder
from robofast.timeline import Timeline
from robofast.transient import is_transient

__all__ = [
    "AllowAllSlews",
    "CleanupReport",
    "GuiderHook",
    "LeaseSource",
    "Observation",
    "ObservationFailed",
    "Sequencer",
    "SequencerConfig",
    "SlewDenied",
    "SlewGuard",
    "SpectrographBusy",
    "SpectrographError",
    "SpectrographFault",
    "SpectrographHook",
    "SpectrographRestart",
    "SpectrumFailed",
    "TelescopeUnit",
    "Unsupported",
]

log = logging.getLogger(__name__)


def _follow_orbit(obs: Observation) -> tuple[Orbit, Any]:
    """A moving target's orbit and site (``obs.follow``)."""
    assert obs.follow is not None
    st = obs.follow["site"]
    return _parsed_follow(
        tuple(sorted(obs.follow["orbit"].items())),
        (float(st["latitude"]), float(st["longitude"]), float(st.get("elevation", 0.0))),
    )


@functools.lru_cache(maxsize=64)
def _parsed_follow(
    orbit: tuple[tuple[str, Any], ...], site: tuple[float, float, float]
) -> tuple[Orbit, Any]:
    return Orbit(**dict(orbit)), sky.Site(*site).location


def _member(device: Any, member: str) -> str:
    """``"<owner name>.<member>"`` for a timeout message, so the recovery
    ladder can tell which device failed; just ``member`` when the device
    has no named owner (never raise: this only labels an error)."""
    name = getattr(getattr(device, "owner", None), "name", None)
    return f"{name}.{member}" if name else member


def _fault_text(error: str) -> str:
    """A cooling fault's own text from the sequencer's error text (its
    exception's repr): from "camera cooling fault" on."""
    i = error.find(COOLING_FAULT)
    if i < 0:
        return error
    text = error[i:]
    return text[:-2] if text.endswith(("')", '")')) else text


def _tried(result: RecoveryResult) -> str:
    return "; ".join(f"{r}: {o}" for r, o in result.tried)


def _follow_place(obs: Observation, when: datetime) -> tuple[float, float]:
    """A moving target's place at ``when``: (ra hours, dec deg)."""
    orbit, location = _follow_orbit(obs)
    ra, dec = orbit.place(when, location)
    return ra / 15.0, dec


def _follow_rate(obs: Observation, when: datetime) -> tuple[float, float]:
    """A moving target's motion at ``when``: (dRA cos Dec, dDec) arcsec/s."""
    orbit, location = _follow_orbit(obs)
    return orbit.rate(when, location)


#: A pointing run's settings (docs/pointing_model.md): the telescope's
#: ``pointing.run`` entry and an observation's ``pointing`` override them.
POINTING_RUN_DEFAULTS: dict[str, Any] = {
    "min_alt": 25.0,
    "max_alt": 85.0,
    "moon_distance": 15.0,
    "max_hour_angle": None,
    "min_dec": None,
    "max_dec": None,
    "settle": 2.0,
    "min_points": 12,
    "significance": 4.0,
    #: Fixed TPOINT terms (None: chosen by pointmodel.select_terms); a first
    #: calibration from a few points fixes the zero points (docs/pointing_model.md).
    "terms": None,
}

#: What a target's acquisition entry passes to the guider (docs/acquisition.md).
ACQ_KEYS = ("mode", "fallback", "companions", "tolerance")

#: Preemption policies, weakest first (module doc).
PREEMPT_POLICIES = ("next", "now-after-readout", "now")


class Preempted(Exception):
    """An observation was stopped by :meth:`Sequencer.preempt`."""


class _PreemptStuck(Exception):
    """A preempted observation did not stop in time; its telescope is fenced."""


class _PreemptAbortFailed(DeviceError):
    """A preempted observation stopped, but its abort commands failed."""


class _RemoteSpectrumLost(Exception):
    """Another enclosure's spectrum this telescope fed ended without its
    frame: reported ``interrupted``, nobody's fault."""


class ObservationFailed(Exception):
    """The observation failed but the telescope is fine (an autofocus that
    found no focus): reported ``failed``, with no error backoff."""


class LampOff(DeviceError):
    """The lamp of a lamp observation went off before its frames were taken
    (its switch's max-on limit, or switched off by hand)."""


class MountNotUsable(Exception):
    """A telescope's mount found not usable (PWI not connected to it, an
    axis disabled) outside an observation's own commands: after an
    operator's manual control ends (docs/console.md, "Manual control"). Its
    message names the telescope's device, so its recovery ladder runs."""


class ManualRefused(Exception):
    """A manual command that cannot be carried out now (said to the operator)."""


class SpectrumFailed(Exception):
    """A spectrum could not be taken: no telescope of its feed was guiding
    when it was due to start, or every one dropped out during it."""


class _LeaderDropped(Exception):
    """The leading telescope failed while its spectrum went on without it:
    the spectrum's outcome is reported, then the telescope's error handled."""

    def __init__(self, error: BaseException) -> None:
        super().__init__(repr(error))
        self.error = error


class LeaseSource(Protocol):
    """Where open leases come from (a supervisor, local or remote)."""

    async def request_open(
        self, holder: str, excused: Mapping[str, str] | None = None
    ) -> OpenLease:
        """Wait for a lease. Cancel-safe: a cancelled request leaves no lease
        outstanding (the sequencer withdraws one when its plan has no light
        work left). ``excused``: telescopes out of the holder's night (name ->
        why); one the supervisor cannot read does not hold the lease back."""
        ...

    async def lease_status(self) -> dict[str, Any] | None:
        """The outstanding lease's :meth:`OpenLease.state`, or None."""
        ...

    async def recover(self, lease_id: int, holder: str) -> bool:
        """Release a dead lease of ``holder``; raise :class:`RecoveryRefused`."""
        ...


class GuiderHook(Protocol):
    """A telescope's guider (:class:`~robofast.guider.service.GuiderRemote`):
    started on target for an observation with ``guide``, checked before each
    exposure, stopped when the observation ends and, first, in every
    cleanup (before parking)."""

    async def start(self, **params: Any) -> Any:
        """Acquire and start guiding; raise if it cannot (bounded)."""
        ...

    async def check(self) -> None:
        """Raise if the guider has failed since :meth:`start`."""
        ...

    async def stop(self, reason: str) -> bool:
        """Stop guiding; bounded, never raises."""
        ...

    # Optional, for the recovery ladder's ``guider`` device
    # (docs/recovery.md): ``async reconnect()`` (close and open the guide
    # camera again; raise if it cannot) and ``async status()``.


class SpectrographHook(Protocol):
    """The enclosure's spectrograph service: a client built by its
    instrument type (:mod:`robofast.instruments`; KiwiSpec's is
    :class:`~robofast.devices.kiwispec_service.KiwiSpecRemote`). Its
    methods raise :class:`SpectrographBusy` when another job holds the
    spectrograph and any other :class:`SpectrographError` when it fails (or
    subclasses of them: :mod:`robofast.instruments`). It may have
    ``record_keys``: keys of a frame's result copied to the top of each
    spectrum's sidecar record, and ``stop()``: end the exposure early and
    keep the frame (``SequencerConfig.spectrum_keep_after``)."""

    async def expose(self, **frame: Any) -> dict[str, Any]:
        """Start one frame; returns the job (``id``, ``state``)."""
        ...

    async def calibrate(
        self, frames: list[dict[str, Any]], night: str | None = None
    ) -> dict[str, Any]:
        """Start a calibration sequence (raw files named for ``night``);
        returns the job."""
        ...

    async def job(self, job_id: int, wait: float = 0.0) -> dict[str, Any]:
        """The job's state (``state``, ``results``, ``error``), waiting up to
        ``wait`` s for it to finish."""
        ...

    async def abort(self, reason: str, *, timeout: float | None = None) -> bool:
        """Abort the running job; bounded, never raises; True if nothing is
        left running."""
        ...

    async def status(self, refresh: bool = False) -> dict[str, Any]: ...


class SlewDenied(Exception):
    """A :class:`SlewGuard` refused a slew; the message says why."""


class SlewGuard(Protocol):
    """Consulted before every slew (not before parking).

    MEarth North's collision checker will implement this: vet the target and
    the path against the other telescopes' positions, and raise
    :class:`SlewDenied` if they could collide. It may hold its own read-only
    grants on the telescopes to read their positions.
    """

    async def check_slew(self, telescope: str, ra_hours: float, dec_deg: float) -> None:
        """Return to allow the slew; raise :class:`SlewDenied` to refuse it."""
        ...


class AllowAllSlews:
    """The default :class:`SlewGuard`: vets nothing, for telescopes the site has
    judged cannot collide."""

    async def check_slew(self, telescope: str, ra_hours: float, dec_deg: float) -> None:
        return None


@dataclass(eq=False)
class TelescopeUnit:
    """One telescope and its camera, as the sequencer drives them.

    ``filterwheel`` is optional; ``port_action`` is the telescope's Alpaca
    ``Action`` that selects an M3 port (None: it cannot). The fields after
    them are the sequencer's per-night state.
    """

    name: str
    telescope: DeviceOwner
    camera: DeviceOwner
    filterwheel: DeviceOwner | None = None
    port_action: str | None = None
    #: The M3 port a spectrum (leader or member) is taken through, selected
    #: with ``port_action`` before the slew, as for an observation naming a
    #: port (MINERVA: the FAU port, which holds the guide camera and the
    #: fiber pick-off). None: spectra leave the M3 where it is.
    spectrum_port: str | None = None
    #: The TRES front end's calibration stage: an Alpaca FilterWheel whose
    #: ``Names`` are its positions (docs/tres_frontend.md); optional.
    calstage: DeviceOwner | None = None
    #: The spectrograph's calibration lamps (docs/pulizzi.md): the lamp
    #: switch (robofast's lamp Switch server) and its setup; both needed for
    #: ``kind="arc"`` and ``kind="lamp_flat"`` observations.
    lamps: DeviceOwner | None = None
    lamp_setup: LampSetup | None = None
    #: Started for observations with ``guide`` (design.md 3.4, docs/guider.md).
    guider: GuiderHook | None = None
    #: The focuser the sequencer moves (autofocus), and the autofocus
    #: setup; both needed for ``kind="autofocus"`` observations.
    focuser: DeviceOwner | None = None
    autofocus: AutofocusSetup | None = None
    consecutive_errors: int = field(default=0, init=False)
    #: Targets whose acquisition failed since the last one that succeeded.
    #: The guider said it has no autofocus config (fau_autofocus skipped).
    fau_autofocus_unconfigured: bool = False
    #: The FAU focus model's terms (docs/autofocus.md, "Predicted FAU
    #: focus"); None: the prediction is the last accepted measurement.
    fau_focus_model: FocusModel | None = None
    acquisition_failed_targets: set[str] = field(default_factory=set, init=False)
    #: The observation it last reported ``unsupported`` (cleared by any other
    #: outcome): the same one again counts as an error (module doc).
    last_unsupported: str | None = field(default=None, init=False)
    #: Its capabilities have been read and told to the plan (or tried).
    capabilities_told: bool = field(default=False, init=False)
    #: Out for the rest of the night, for what no check can clear (frames
    #: that cannot be written, a telescope task that would not stop; module
    #: doc, "Sitting out"); only an operator's ``readmit`` lets it back.
    gave_up: bool = field(default=False, init=False)
    #: Sitting out (module doc, "Sitting out"): why, or None. It is out of
    #: the plan and holds nobody's enclosure open; at each observation
    #: boundary and every ``sit_out_recheck`` s it is checked and rejoins
    #: when the check passes.
    sitting_out: str | None = field(default=None, init=False)
    #: The device whose check lets it back (its recovery ladder's).
    sit_out_device: str | None = field(default=None, init=False)
    #: Out after the same error ``max_consecutive_errors`` times in a row
    #: (JDE 2026-12-18): no automatic check, only the escalation agent's
    #: retry (verified) or an operator's ``readmit`` lets it back.
    readmit_required: bool = field(default=False, init=False)
    #: ``time.monotonic()``: not before this, the next ladder climb while
    #: sitting out; and when it was last checked.
    sit_out_climb_at: float = field(default=0.0, init=False)
    sit_out_checked_at: float = field(default=0.0, init=False)
    #: At its last check the plan had only dark work for it (a calibration
    #: run): with every telescope out on dark work, the run ends.
    sit_out_dark_only: bool = field(default=False, init=False)
    #: The signature of its last error (robofast.escalation.fault_signature)
    #: and how many in a row had it.
    error_signature: str | None = field(default=None, init=False)
    same_errors: int = field(default=0, init=False)
    #: The plan has nothing more for it tonight.
    finished: bool = field(default=False, init=False)
    #: ``time.monotonic()`` before which it waits out an error backoff.
    retry_at: float = field(default=0.0, init=False)
    #: A pending preemption (the strongest asked for since the telescope
    #: last asked the plan), when it was asked for, and why.
    preempt_policy: str | None = field(default=None, init=False)
    preempt_t: float = field(default=0.0, init=False)
    preempt_reason: str = field(default="", init=False)
    #: Set by :meth:`Sequencer.preempt`: wakes the telescope task.
    wake: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    #: An exposure has been started and not yet read out.
    exposing: bool = field(default=False, init=False)
    #: Following a moving target: the mount's RA/Dec rates were set (they
    #: are set back to 0, sidereal, when the observation ends, and before
    #: any later slew if that failed).
    follow_rates: bool = field(default=False, init=False)
    #: Waiting out an :class:`~robofast.plan.Idle`.
    idle: bool = field(default=False, init=False)
    #: ``time.monotonic()`` since when the plan has answered only Idle (None:
    #: it is not idle).
    idle_since: float | None = field(default=None, init=False)
    #: An autofocus was cut short: the focuser position to return to before
    #: the next light observation (None: nothing to undo).
    focus_restore: float | None = field(default=None, init=False)
    #: Every autofocus result tonight (:class:`~robofast.autofocus.AutofocusResult`).
    autofocus_results: list[Any] = field(default_factory=list, init=False)
    #: The spectrum this telescope leads or feeds (its id), while it does.
    spectrum: str | None = field(default=None, init=False)
    #: An operator asked to park it now (why; :meth:`Sequencer.request_park`).
    park_requested: str | None = field(default=None, init=False)
    #: robofast's pointing model (docs/pointing_model.md): applied to every
    #: slew, measured on every solved frame, built by ``kind="pointing_model"``.
    pointing: PointingCorrector | None = None
    #: Alarms raised tonight (the status snapshot carries them to the console
    #: and the notifier).
    alarms: list[str] = field(default_factory=list, init=False)
    #: The generation in which the mount's own pointing model was switched off.
    vendor_off_gen: int | None = field(default=None, init=False)
    #: The rotator the sequencer may move, and the PA calibration setup
    #: (docs/rotcal.md): ``kind="rotator_calibration"``.
    rotator: DeviceOwner | None = None
    pa_calibration: RotatorSetup | None = None
    #: The recovery ladder (docs/recovery.md): what to try when one of its
    #: devices fails, before giving up for the night.
    recovery: RecoveryLadder | None = None
    #: Twilight sky flats (docs/skyflats.md): ``kind="sky_flat"``.
    flats: FlatConfig | None = None
    #: The atmospheric dispersion corrector's tracking switch (an Alpaca
    #: Switch, robofast's ADC server: docs/adc.md); optional. Tracking on
    #: once on target for light frames, off (prisms neutral) at cleanup.
    adc: DeviceOwner | None = None
    #: Its switches by name (robofast/adc.py; the telescope's ``adc``
    #: entry may rename them).
    adc_switches: ADCSwitches = field(default_factory=ADCSwitches)
    #: How the guider identified the last target (docs/acquisition.md).
    acquisition: dict[str, Any] | None = field(default=None, init=False)
    #: The guider's start parameters for the observation being guided, for
    #: a restart when its guider gives up mid-observation (module doc,
    #: "Guiding lost"); None outside a guided observation.
    guide_params: dict[str, Any] | None = field(default=None, init=False)
    #: Its last guide restart that guided (time.monotonic()) and the failed
    #: restarts in a row before it (SequencerConfig.guide_restarts).
    guide_restarted_at: float | None = field(default=None, init=False)
    guide_restart_fails: int = field(default=0, init=False)
    #: Keeps the camera cooled (docs/cooling.md); None: robofast leaves
    #: its cooler alone.
    cooling: CameraCooling | None = None
    #: Why its camera is disabled for the night (a cooler that cannot reach
    #: its setpoint, module doc), or None: no more exposures on it.
    camera_disabled: str | None = field(default=None, init=False)
    #: This run homed (or tried to home) its rotator: not again tonight.
    rotator_home_done: bool = field(default=False, init=False)
    #: The incident being escalated (an agent working on one of its devices,
    #: robofast/escalation.py): out of the plan until it ends.
    escalation: Incident | None = field(default=None, init=False)
    #: Every incident tonight, finished or not (the status snapshot carries
    #: the finished ones' summaries to the console and the notifier).
    incidents: list[Incident] = field(default_factory=list, init=False)
    #: Incidents opened tonight by earlier runs of the night (module doc,
    #: "The night's decisions"): this run's are numbered after them.
    incidents_before: int = field(default=0, init=False)
    #: Decisions restored from an earlier run of the night (``gave_up``,
    #: ``camera_disabled``) -> why: not this run's to report.
    restored: dict[str, str] = field(default_factory=dict, init=False)
    #: Set when an escalation ends: wakes whatever waits for it to rejoin.
    rejoin: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    #: The observation being tried (its name, ``time.monotonic()`` at its
    #: start) until it is reported: the target retry guard (module doc, "A
    #: target that fails at once") counts its outcome.
    attempt: tuple[str, float] | None = field(default=None, init=False)
    #: That guard's state: the target that last ended with no frame, when
    #: its tries did (``time.monotonic()``, within ``target_retry_window``),
    #: how many holds it caused in a row, and the end of the current hold.
    quick_target: str | None = field(default=None, init=False)
    quick_fails: list[float] = field(default_factory=list, init=False)
    target_holds: int = field(default=0, init=False)
    hold_until: float = field(default=0.0, init=False)

    @property
    def active(self) -> bool:
        return not (self.gave_up or self.finished)

    @property
    def usable(self) -> bool:
        """Active and not sitting out: may be handed an observation."""
        return self.active and self.sitting_out is None

    def no_errors(self) -> None:
        """An observation ended well: no errors in a row."""
        self.consecutive_errors = 0
        self.same_errors = 0
        self.error_signature = None


@dataclass
class SequencerConfig:
    poll_interval: float = 0.5
    slew_timeout: float = 120.0
    #: Allowance on top of the exposure time for readout before giving up.
    readout_margin: float = 60.0
    lease_renew_interval: float = 10.0
    #: How long a cancelled observing task gets to finish before quarantine.
    cancel_ack_timeout: float = 10.0
    park_timeout: float = 120.0
    #: Rotator home on evidence (docs/guider.md, "Rotation"; JDE 2026-12-11:
    #: the home search is fragile, so only when it is known to be needed):
    #: when a telescope's guider reports evidence that the sky PA is off
    #: (``rotation_evidence_n`` significant acquisitions in a row that
    #: agree), the telescope is parked between targets and its spectrum port's
    #: rotator homed (the telescope's ``Action RotatorFindHome``; the PWI
    #: server refuses unless parked and ``allow_rotator_home``). At most
    #: once a night per telescope (night state), no retry. No homing loops,
    #: ever (:mod:`robofast.rotator_home_guard`, a file that outlives runs
    #: and nights): a failed home, or a first acquisition after a home that
    #: still disagrees, disables homing for that telescope until an
    #: operator re-enables it. Never at startup, never a recovery-ladder
    #: rung. Off unless a site turns it on; refused without a guard file.
    rotator_home: bool = False
    rotator_home_timeout: float = 460.0
    #: The guard file; default ``<night state>.rotator-home.json`` next to
    #: the night state file.
    rotator_home_state: str | None = None
    #: Per-device abort policy: "abort" discards the frame, "stop" keeps it.
    abort_policy: str = "abort"
    #: After a telescope's error, wait this long before its next try; after
    #: this many errors **of the same kind** in a row (the same
    #: :func:`~robofast.escalation.fault_signature`) escalate and sit out
    #: until let back in (module doc, "Sitting out"; JDE 2026-12-18).
    error_backoff: float = 300.0
    max_consecutive_errors: int = 3
    #: A telescope sitting out is checked (its device's recovery-ladder
    #: verify, then if that fails its ladder) at every observation boundary
    #: of the others (at most every ``sit_out_min_gap`` s) and at least every
    #: ``sit_out_recheck`` s; its ladder is climbed at most every
    #: ``sit_out_recheck`` s (module doc, "Sitting out").
    sit_out_recheck: float = 900.0
    sit_out_min_gap: float = 60.0
    #: A telescope waiting out its backoff keeps the generation, and so the
    #: enclosure, open (legacy: the roof stayed open between targets; onsky
    #: 2026-12-10 the backoff of T1 and T2 together closed Aqawan 1). False:
    #: when no telescope is left working the enclosure closes, and a
    #: telescope still backing off waits a full backoff closed.
    backoff_keeps_open: bool = True
    #: A guider that works but cannot acquire fails the target (it is
    #: skipped, no device recovery); this many different targets failing in
    #: a row count as the telescope's error (onsky1210).
    max_acquisition_failures: int = 3
    #: A guider that gives up in the middle of an observation (``failed``:
    #: its own re-acquisitions spent) is started again on the same target,
    #: up to this many failed restarts in a row before it is the
    #: telescope's error (module doc, "Guiding lost"; JDE 2026-12-15: "we
    #: shouldn't just give up, we should restart the acquisition"). A
    #: restart whose guiding fails again within ``guide_restart_hold`` s
    #: counts as a failed one, so a star that cannot be held still ends it.
    #: 0: off.
    guide_restarts: int = 3
    guide_restart_hold: float = 60.0
    #: Before guiding a spectrum, focus with the guide camera (the guider's
    #: ``autofocus``; legacy rv_control.acquireFocusGuide focused the FAU
    #: before every spectrum). A guider without an autofocus config is
    #: skipped (once noted); a failed focus is alarmed and the spectrum goes on
    #: at the focus it had.
    fau_autofocus: bool = True
    #: The FAU autofocus exposes as the target's acquisition does
    #: (``acquisition_config.exposure_time``). None (the default): every
    #: target is focused, however long its exposure (JDE 2026-12-12: focus,
    #: especially the night's first, is worth the time). A number: a target
    #: needing longer exposures is skipped and the focus kept.
    fau_autofocus_max_exptime: float | None = None
    #: A target fainter than this (its ``target_mag``, the guide camera's
    #: band; spectrum ``acquisition.mag``) is not focused with the FAU and
    #: the focus is kept: its defocused sweep points are too faint to
    #: measure. None (the default): no limit. MINERVA 11.4 (V, the 2%
    #: pickoff at 15 s; n20261213: HIP103393, V 11.9, "0 usable points of
    #: 9" two nights running, ~450 s each telescope).
    fau_autofocus_max_mag: float | None = None
    #: Whether a predicted FAU focus may stand in for the measurement
    #: (docs/autofocus.md, "Predicted FAU focus"). "always" (the default):
    #: measure before every spectrum, as before, and only log what
    #: "predict" would have done (``fau_autofocus_shadow`` before the run,
    #: ``fau_autofocus_shadow_result`` after it). "predict": skip the
    #: measurement when nothing forces one, moving the focuser to the
    #: prediction plus the fiber focus offset (``fau_autofocus_skipped``,
    #: reason "predicted"). Focuser units below (um at 1 um/step).
    fau_autofocus_policy: str = "always"
    #: Skip only when the prediction's sigma is at most this.
    fau_autofocus_max_sigma: float = 150.0
    #: sigma = sqrt(s0^2 + (per_hour dt_h)^2 + (per_sinalt |d sin alt|)^2
    #: + (per_m1 |d M1|)^2), each difference from the anchor (the last
    #: accepted measurement); infinite when a value it needs (a nonzero
    #: coefficient) is not valid at both ends.
    fau_autofocus_sigma_s0: float = 100.0
    fau_autofocus_sigma_per_hour: float = 49.0
    fau_autofocus_sigma_per_sinalt: float = 188.0
    fau_autofocus_sigma_per_m1: float = 0.0
    #: Measure when the anchor is older than this (s).
    fau_autofocus_max_anchor_age: float = 5400.0
    #: Measure when the telescope's previous FAU focus decision was longer
    #: ago than this (s): it was idle (closed, sitting out, other work).
    fau_autofocus_max_idle: float = 3600.0
    #: Measure when the focuser is further than this from where it was
    #: left (moved by something else, or PWI restarted).
    fau_autofocus_focuser_tolerance: float = 50.0
    #: Measure after this many skips in a row.
    fau_autofocus_max_consecutive_skips: int = 2
    #: The focus-model value guards (robofast.autofocus.ValueGuards):
    #: temperatures outside [min, max] C, exactly 0.0, and a value unchanged
    #: for longer than ``focus_value_stale_after`` s (None: never stale) are
    #: not believed.
    focus_value_min_temp: float = -30.0
    focus_value_max_temp: float = 45.0
    focus_value_zero_invalid: bool = True
    focus_value_stale_after: float | None = 3600.0
    #: The guide star's FWHM against its night's baseline (log only;
    #: ``focus_drift_suspected``): the median over ``focus_drift_window`` s
    #: above ``focus_drift_ratio`` x the baseline (the
    #: ``focus_drift_percentile`` percentile of tonight's samples), at most
    #: every ``focus_drift_interval`` s per telescope. False: off.
    focus_drift_monitor: bool = True
    focus_drift_ratio: float = 1.3
    focus_drift_window: float = 300.0
    focus_drift_percentile: float = 10.0
    focus_drift_interval: float = 900.0
    #: Bound on one call to the plan provider's ``next_observation``.
    plan_timeout: float = 30.0
    #: At startup, how often to re-check a predecessor's lease or retry its
    #: recovery.
    recover_poll: float = 1.0
    #: When every telescope of the generation has been idle this long, end
    #: the generation (park, release the lease) and wait without a lease
    #: (module doc); None: never.
    idle_release_after: float | None = 900.0
    #: While a lease is refused (bad weather, a fault, a mode that never
    #: opens), ask the plan again this often; once no telescope has light
    #: work, withdraw the request (module doc, "The closed phase").
    lease_wait_recheck: float = 60.0
    #: Bounds on a filter wheel move and on an M3 port selection.
    filter_timeout: float = 60.0
    port_timeout: float = 60.0
    #: Bound on a calibration-stage move (the legacy TRES window waits 60 s).
    calstage_timeout: float = 60.0
    #: How long to wait for the ADC to settle on a new target (docs/adc.md);
    #: past it the frames are taken anyway, with a warning.
    adc_settle_timeout: float = 60.0
    #: Spectra (module doc, "Spectra"): how long the leading telescope waits
    #: for the rest of the feed to be guiding before it starts with those
    #: that are; how often each feeding telescope checks its guider and its
    #: mount during a spectrum; the spectrograph job poll; the bound on one
    #: spectrum beyond its exposure time (readout, saving); locate the fiber
    #: with the backlight before guiding (bounded by ``locate_timeout``; on
    #: failure the guider's configured fiber position is used, as legacy
    #: did); and how long a cleanup waits for the spectrograph to abort
    #: before it parks anyway.
    spectrum_ready_timeout: float = 300.0
    #: A telescope of the feed that is ready keeps waiting past
    #: ``spectrum_ready_timeout`` for a partner still preparing the same
    #: spectrum (slewing, focusing, acquiring), up to this long from its own
    #: readiness; a partner whose preparation has failed is not waited for
    #: (module doc, "Spectra"). MINERVA n20261213: a 6-13 min autofocus on
    #: one telescope made the other give up after 5 min, four times.
    spectrum_partner_wait: float = 1200.0
    #: Spectra shared across enclosures (docs/kiwispec.md, "Shared
    #: sessions"; JDE 2026-12-19: every spectroscopic telescope observes the
    #: same star in the same exposure): "lead" (this enclosure opens the
    #: site's spectra on the spectrograph's session board) or "follow" (its
    #: telescopes join them, and never start one while a lead enclosure is
    #: working); None: not shared. ``shared_spectra_poll``: how often (s) the
    #: board is read and this sequencer's heartbeat posted;
    #: ``shared_hold_open``: how long (s) after the last shared spectrum a
    #: follower's enclosure stays open for the next.
    shared_spectra: str | None = None
    shared_spectra_poll: float = 10.0
    shared_hold_open: float = 1200.0
    #: When every telescope of the feed drops out of a spectrum that has
    #: exposed at least this long (s), the exposure is stopped -- read out
    #: and kept, ``ended_by`` ``stop`` -- rather than aborted; the
    #: observation still fails (module doc, "Spectra"). None: always abort.
    #: MINERVA n20261213: HIP57361's 17 min of a 30 min exposure were
    #: thrown away when both telescopes lost the star in wind. Legacy never
    #: aborted a spectrum for a guider loss.
    spectrum_keep_after: float | None = 120.0
    spectrum_check_interval: float = 2.0
    #: During a spectrum, a feeding telescope's check that fails with a
    #: *transient* error (a guider or mount read that times out, a device
    #: server's 0x502, a transport error: robofast.transient) is tolerated
    #: for this long from the first before the telescope drops out (module
    #: doc, "Spectra"); a definite failure (not tracking, a failed guider)
    #: still drops it at once. MINERVA 2026-12-11 04:54 MST: one Tracking
    #: read timed out in a ~30 s network blip and dropped T1. 0: off.
    spectrum_grace: float = 60.0
    spectrum_poll: float = 2.0
    spectrum_margin: float = 180.0
    #: Bound on the per-telescope header snapshot read as each spectrum
    #: frame starts (module doc, "Spectra"); what is not read by then is
    #: ``UNKNOWN`` in the header.
    spectrum_header_timeout: float = 10.0
    locate_fiber: bool = True
    locate_timeout: float = 60.0
    spectrograph_abort_wait: float = 10.0
    #: Spectrograph health (module doc): after this many spectrograph
    #: faults in a row it is marked down (an alarm; no more spectra are
    #: scheduled, imaging goes on); while down, its status is checked every
    #: ``spectrograph_recovery_interval`` s and, with
    #: ``spectrograph_auto_recover``, it is marked up again once a check
    #: passes (else only the operator's clear does). How long a spectrum
    #: request waits in the spectrograph service's queue while another
    #: enclosure holds it (docs/kiwispec.md, "Sharing the spectrograph").
    spectrograph_max_failures: int = 3
    spectrograph_recovery_interval: float = 300.0
    spectrograph_auto_recover: bool = True
    spectrograph_queue_wait: float = 600.0
    #: Operating modes (docs/modes.md): while the enclosure's mode does not
    #: let the plan run (``manual``, ``shadow``), how long a telescope waits
    #: (Idle) before it asks again.
    mode_idle: float = 10.0
    #: Config-defined sequences (docs/sequences.md): how long a sequence's
    #: cleanup (lamps off, the calibration stage out, ...) may take.
    sequence_cleanup_timeout: float = 120.0
    #: The target retry guard (module doc, "A target that fails at once"):
    #: after ``target_quick_failures`` tries of one target in a row that
    #: ended with no frame within ``target_retry_window`` s, the telescope
    #: holds ``target_retry_backoff`` s before it asks the plan again,
    #: doubling with every hold in a row, up to ``target_retry_max``.
    target_quick_failures: int = 3
    target_retry_window: float = 60.0
    target_retry_backoff: float = 30.0
    target_retry_max: float = 600.0
    #: Telemetry between events (module doc, "Telemetry between events"):
    #: read each telescope's PWI ``Action("Status")`` this often (s) and
    #: publish it to the value registry; 0 disables. Each read is bounded
    #: by ``pwi_status_timeout``.
    pwi_status_interval: float = 15.0
    pwi_status_timeout: float = 5.0


#: The longest wait between PWI status reads for a telescope whose reads
#: keep failing (module doc, "Telemetry between events").
PWI_BACKOFF_MAX = 120.0


#: The telescope Action that stops the fiber port's rotator derotating
#: (pwi_server ``RotatorDerotateStop``), sent whenever the sequencer selects a
#: telescope's ``spectrum_port``, and how long it may take (s).
FAU_DEROTATE_ACTION = "RotatorDerotateStop"
FAU_DEROTATE_TIMEOUT = 30.0


#: In the error of ``max_acquisition_failures`` failed acquisitions in a
#: row: the guider's recovery ladder takes it (:meth:`Sequencer._recover_device`).
ACQUISITIONS_FAILED = "targets in a row failed"


def pwi_backoff(delay: float, outcome: str, interval: float) -> float:
    """The wait before a telescope's next PWI status read: ``interval``
    after a read that worked or was skipped; after a failure, the last wait
    doubled (at least ``2 * interval``), capped at :data:`PWI_BACKOFF_MAX`
    (but never below ``interval``)."""
    if outcome != "failed":
        return interval
    return max(interval, min(max(2 * delay, 2 * interval), PWI_BACKOFF_MAX))


#: Job states that mean the spectrograph is exposing (no restart then).
_JOB_ACTIVE = ("queued", "running")


@dataclass
class SpectrographRestart:
    """The spectrograph's restart rung (module doc, "Spectrograph health";
    the enclosure config's ``spectrograph.restart``, docs/kiwispec.md):
    ``hook`` (``{"command": [...]}`` or ``{"url": ..., "method"?}``, run by
    :func:`robofast.recovery.run_hook`, bounded by ``timeout``; it exits 0
    only once the spectrograph PC's server listens again), then ``settle``
    s; at most ``max_restarts`` a night, ``min_interval`` s apart."""

    hook: dict[str, Any]
    timeout: float = 300.0
    settle: float = 10.0
    max_restarts: int = 1
    min_interval: float = 1800.0

    #: The config keys besides the hook's own.
    KEYS = ("timeout", "settle", "max_restarts", "min_interval")

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> SpectrographRestart:
        if not isinstance(d, dict):
            raise ValueError("spectrograph.restart: {'command': [...], ...}")
        d = {k: v for k, v in d.items() if not k.startswith("_")}
        hook = {k: v for k, v in d.items() if k not in cls.KEYS}
        unknown = set(hook) - {"command", "url", "method"}
        if unknown:
            raise ValueError(f"spectrograph.restart: unknown keys {sorted(unknown)}")
        cmd = hook.get("command")
        if cmd is not None and (not isinstance(cmd, list) or not cmd):
            raise ValueError("spectrograph.restart.command: a list (no shell)")
        if not (cmd or hook.get("url")):
            raise ValueError("spectrograph.restart: a command or a url")
        r = cls(hook, **{k: d[k] for k in cls.KEYS if k in d})
        r.timeout, r.settle = float(r.timeout), float(r.settle)
        r.max_restarts, r.min_interval = int(r.max_restarts), float(r.min_interval)
        if r.timeout <= 0 or r.settle < 0 or r.max_restarts < 0 or r.min_interval < 0:
            raise ValueError(
                "spectrograph.restart: timeout > 0; settle, max_restarts, min_interval >= 0"
            )
        return r


@dataclass
class CleanupReport:
    """What a cleanup achieved, by telescope name."""

    generation: int
    telescopes: list[str] = field(default_factory=list)
    #: Telescopes whose camera was mid-exposure and accepted the abort.
    aborted: list[str] = field(default_factory=list)
    #: Telescopes confirmed parked.
    parked: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    duration: float = 0.0
    #: The spectrograph's abort: None (nothing of ours was running), True
    #: (it ended), False (it did not confirm).
    spectrograph_aborted: bool | None = None
    #: Lamps switched off by the cleanup (``telescope:lamp``).
    lamps_off: list[str] = field(default_factory=list)

    @property
    def all_parked(self) -> bool:
        return set(self.parked) == set(self.telescopes)


@dataclass(eq=False)
class _Generation:
    """Shared state of one generation's telescope tasks."""

    gen: int
    #: None for a closed generation (dark frames, no lease).
    lease: OpenLease | None
    #: Telescopes observing (not finished, given up, or waiting out a backoff).
    working: set[str]
    #: Set once ``working`` is empty: the generation is over.
    idle: asyncio.Event = field(default_factory=asyncio.Event)
    #: Set when every working telescope has been idle for
    #: ``idle_release_after``: they all leave the generation.
    idle_release: asyncio.Event = field(default_factory=asyncio.Event)
    #: Filter wheel grants, for the telescopes that have one.
    filterwheels: dict[str, Grant] = field(default_factory=dict)
    #: Calibration-stage grants (the TRES front end), per telescope.
    calstages: dict[str, Grant] = field(default_factory=dict)
    #: Lamp-switch grants, per telescope with lamps.
    lamps: dict[str, Grant] = field(default_factory=dict)
    #: Focuser grants, for the telescopes whose focuser the sequencer moves.
    focusers: dict[str, Grant] = field(default_factory=dict)
    #: Rotator grants, for the telescopes whose rotator the sequencer moves.
    rotators: dict[str, Grant] = field(default_factory=dict)
    #: Telescopes that left the generation in the middle of a backoff.
    backing_off: set[str] = field(default_factory=set)
    #: Telescopes waiting out a backoff that keep the generation going
    #: (``backoff_keeps_open``): not working, but the generation is not over.
    waiting: set[str] = field(default_factory=set)
    errors: int = 0
    revoked: bool = False
    #: Spectra being taken, by id.
    spectra: dict[str, _Spectrum] = field(default_factory=dict)
    #: The spectrograph for this generation (None: the sequencer has none).
    spectrograph: _SpecGate | None = None
    #: Grants made during the generation (manual control), fenced with the rest.
    extra_grants: list[Grant] = field(default_factory=list)

    @property
    def closed(self) -> bool:
        return self.lease is None

    def leave_working(self, telescope: str) -> None:
        """Stop working, but stay if waiting out a backoff (``waiting``)."""
        self.working.discard(telescope)
        if not self.working and not self.waiting:
            self.idle.set()

    def leave(self, telescope: str) -> None:
        self.working.discard(telescope)
        self.waiting.discard(telescope)
        if not self.working and not self.waiting:
            self.idle.set()


class _SpecGate:
    """This generation's way to the spectrograph: like a grant, it is revoked
    when the generation is fenced, so nothing new is started after that."""

    def __init__(self, hook: SpectrographHook) -> None:
        self.hook = hook
        self.revoked: str | None = None

    def revoke(self, reason: str) -> None:
        if self.revoked is None:
            self.revoked = reason

    def _check(self) -> None:
        if self.revoked is not None:
            raise GrantRevoked(f"spectrograph: {self.revoked}")

    async def expose(self, **frame: Any) -> dict[str, Any]:
        self._check()
        return await self.hook.expose(**frame)

    async def calibrate(
        self, frames: list[dict[str, Any]], night: str | None = None
    ) -> dict[str, Any]:
        self._check()
        return await self.hook.calibrate(frames, night=night)


@dataclass
class SpectrumFrame:
    """One spectrum (or spectrograph calibration frame) as taken: the raw
    file's name on the spectrograph PC and the sidecar (relative to the data
    root; None without a :class:`~robofast.spectra.SpectrumRecorder`)."""

    file: str
    path: str | None
    record: dict[str, Any]


@dataclass(eq=False)
class _Spectrum:
    """One spectrum fed by several telescopes (module doc, "Spectra")."""

    id: str
    obs: Observation
    leader: str
    #: Telescopes the leader waits for (the feed, less those not working).
    expected: set[str]
    #: Its id on the spectrograph's session board (shared spectra), or None,
    #: and the other enclosures' telescopes ready on it.
    board: str | None = None
    remote_ready: list[str] = field(default_factory=list)
    #: Guiding, ready to feed: telescope -> time.monotonic().
    ready: dict[str, float] = field(default_factory=dict)
    #: Dropped out: telescope -> why.
    dropped: dict[str, str] = field(default_factory=dict)
    #: The first exposure has started: nobody joins any more.
    started: bool = False
    #: Every telescope dropped out and the exposure was stopped and kept
    #: (SequencerConfig.spectrum_keep_after).
    feed_lost_kept: bool = False
    #: Each member's telescope grant, for the header snapshot (read only).
    grants: dict[str, Any] = field(default_factory=dict)
    #: Telescopes restarting their guider now (module doc, "Guiding
    #: lost"), and each one's restarts in this spectrum.
    restarting: set[str] = field(default_factory=set)
    guide_restarts: dict[str, int] = field(default_factory=dict)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    #: Set (and replaced) on every change: a telescope ready or dropped, a
    #: frame begun or ended.
    tick: asyncio.Event = field(default_factory=asyncio.Event)

    def pulse(self) -> None:
        self.tick.set()
        self.tick = asyncio.Event()

    def active(self) -> list[str]:
        return sorted(t for t in self.ready if t not in self.dropped)

    def guided(self) -> list[str]:
        """The active telescopes not restarting their guider: an exposure
        with none of them is one with nobody guiding (module doc, "Guiding
        lost")."""
        return [t for t in self.active() if t not in self.restarting]

    def mark_ready(self, telescope: str) -> None:
        self.expected.add(telescope)
        self.ready[telescope] = time.monotonic()
        self.pulse()

    def drop(self, telescope: str, why: str) -> None:
        if telescope not in self.dropped:
            self.dropped[telescope] = why
            self.pulse()


#: Events that record a decision for the night (module doc, "The night's
#: decisions"): the night state file is written when one is emitted.
NIGHT_EVENTS = frozenset({"giving_up", "camera_disabled", "incident"})
#: A device error's member ("t1.camera.StartExposure:" -> "t1.camera:").
_MEMBER = re.compile(r"\b([\w-]+\.[\w-]+)\.[A-Za-z_]\w*:")


class Sequencer:
    """The sequencer of one enclosure.

    ``telescopes`` lists its :class:`TelescopeUnit` objects; ``telescope``
    and ``camera`` are a shorthand for a single unit named after the
    telescope owner. ``plan`` is a :class:`~robofast.plan.PlanProvider`,
    or a function ``() -> Observation | None`` (called for each
    observation).
    """

    def __init__(
        self,
        name: str,
        *,
        supervisor: SafetySupervisor | LeaseSource,
        plan: PlanProvider | Callable[..., Observation | None],
        timeline: Timeline,
        telescopes: Sequence[TelescopeUnit] = (),
        telescope: DeviceOwner | None = None,
        camera: DeviceOwner | None = None,
        config: SequencerConfig | None = None,
        slew_guard: SlewGuard | None = None,
        imaging: Imaging | None = None,
        spectrograph: SpectrographHook | None = None,
        spectrograph_names: dict[str, str] | None = None,
        spectra: SpectrumRecorder | None = None,
        clock: Clock | None = None,
        sequences: dict[str, Any] | None = None,
        night_rule: NightRule | None = None,
        night_state: str | Path | None = None,
        spectrograph_restart: SpectrographRestart | None = None,
        acquisition_samples: str | Path | None = None,
    ) -> None:
        units = list(telescopes)
        if telescope is not None or camera is not None:
            if telescope is None or camera is None or units:
                raise ValueError("give telescopes=[...], or both telescope= and camera=")
            units = [TelescopeUnit(telescope.name, telescope, camera)]
        if not units:
            raise ValueError("a sequencer needs at least one telescope")
        self.units = {u.name: u for u in units}
        if len(self.units) != len(units):
            raise ValueError("telescope names must be unique")
        self.name = name
        self.supervisor = supervisor
        self.plan = as_plan(plan)
        self.timeline = timeline
        self.config = config or SequencerConfig()
        self.slew_guard: SlewGuard = slew_guard or AllowAllSlews()
        #: The frame pipeline (module doc), or None: frames are not saved.
        self.imaging = imaging
        #: The value registry (the frame pipeline's, else a private one):
        #: autofocus results and the focus model's inputs.
        self.registry = imaging.registry if imaging is not None else ValueRegistry()
        #: The enclosure's spectrograph (module doc, "Spectra"), the names its
        #: service knows the telescopes by (default: the same), and the
        #: spectrum sidecar writer (None: records are kept only in
        #: :attr:`spectrum_records`).
        self.spectrograph = spectrograph
        #: Shared spectra (docs/kiwispec.md, "Shared sessions"): a lease is
        #: held now (the heartbeat lists working telescopes only then), and
        #: each spectrum's id on the session board.
        self._site_open = False
        self._board_ids: dict[str, str] = {}
        self._board_owner: dict[str, str] = {}
        self._board_announcing: dict[tuple[str, str], asyncio.Task] = {}
        self.spectrograph_names = dict(spectrograph_names or {})
        #: The enclosure config's sequences, by name (docs/sequences.md;
        #: robofast.sequences.sequences_from_config), and their
        #: cleanups still running after a cancellation, per telescope.
        self.sequences: dict[str, Any] = dict(sequences or {})
        self._sequence_cleanups: dict[str, set[asyncio.Task]] = {}
        self.spectra = spectra
        #: The one clock every night name and time stamp comes from
        #: (robofast.clock): the frames, the sidecars, the spectrograph's
        #: file names, the autofocus results. Give the dispatch scheduler the
        #: same one (sequencer_service.build does). Default: the host's.
        self.clock: Clock = clock or real_clock
        if imaging is not None:
            imaging.set_clock(self.clock)
        if spectra is not None:
            spectra.clock = self.clock
        #: The site's night rule (robofast.clock; :attr:`night_rule`).
        self._night_rule = night_rule
        if night_rule is not None:
            if imaging is not None:
                imaging.store.rule = night_rule
            if spectra is not None:
                spectra.rule = night_rule
        #: Per telescope: it offers robofast's PWI ``Action("Status")`` (the
        #: spectrum header's snapshot reads it).
        self._status_action: dict[str, bool] = {}
        #: Spectrograph health (module doc): faults in a row, and why it is
        #: down (None: up).
        self.spectrograph_failures = 0
        self.spectrograph_down: str | None = None
        self._spec_recovery: asyncio.Task | None = None
        #: The restart rung (module doc, "Spectrograph health"; None: none),
        #: the hook runner (tests pass fakes), tonight's restarts
        #: (``time.monotonic``; kept in the night state by the sequencer's
        #: clock), and whether their running out has been escalated.
        self.spectrograph_restart = spectrograph_restart
        self.restart_hook: Callable[[dict[str, Any], float], Awaitable[str]] = run_hook
        self.spectrograph_restarts: list[float] = []
        self._spec_restarts_escalated = False
        #: Escalations running (an agent at work; docs/recovery.md), agent
        #: runs per (telescope, device) and the faults escalated tonight.
        self._escalations: set[asyncio.Task] = set()
        self._agent_runs: dict[tuple[str, str], int] = {}
        self._faults_escalated: dict[tuple[str, str], str] = {}
        #: The night's decisions, kept across the night's runs (module doc,
        #: "The night's decisions"); None: this run's only.
        self.night_state: NightState | None = None
        if night_state is not None:
            self.night_state = NightState(
                night_state,
                lambda when: (self.night_rule or NightRule()).name(when),
                lambda: self.clock(),
            )
        #: Where guider acquisitions are kept as pointing samples when the
        #: telescope has no pointing model store (docs/pointing_model.md,
        #: "Acquisition samples"); None: only there.
        self.acquisition_samples = (
            None if acquisition_samples is None else pointmodel.SampleLog(acquisition_samples)
        )
        #: The rotator home's persistent guard (None: no file, no homing).
        self.rotator_home_guard: RotatorHomeGuard | None = None
        guard_path = self.config.rotator_home_state
        if guard_path is None and night_state is not None:
            guard_path = str(Path(night_state).with_suffix(".rotator-home.json"))
        if guard_path:
            self.rotator_home_guard = RotatorHomeGuard(
                guard_path, lambda: self.clock().isoformat(timespec="seconds")
            )
        #: Every spectrum and spectrograph calibration frame taken tonight.
        self.spectrum_records: list[dict[str, Any]] = []
        #: Pointing models built tonight (docs/pointing_model.md).
        self.pointing_models: list[Any] = []
        #: Sky flats taken tonight: (telescope, FlatFrame).
        self.flat_frames: list[Any] = []
        #: PA calibrations measured tonight (docs/rotcal.md).
        self.pa_calibrations: list[Any] = []
        #: The spectrograph job this sequencer started and has not seen end,
        #: and the telescope that started it.
        self._spec_job: int | None = None
        self._spec_job_owner: str | None = None
        #: One spectrograph job at a time from this sequencer; one fiber
        #: location (backlight) at a time.
        self._spec_lock = asyncio.Lock()
        self._locate_lock = asyncio.Lock()
        #: Spectra finished tonight, by id (a late member does not start one again).
        self._spectra_done: dict[str, str] = {}
        #: Spectrum id -> the telescopes now preparing or feeding it (in
        #: _observe), and those whose observation of it has ended.
        self._spectrum_preparing: dict[str, set[str]] = {}
        self._spectrum_left: dict[str, set[str]] = {}
        self._report_files = _accepts_files(self.plan.report)
        #: The enclosure's operating mode, as the plan is asked
        #: (robofast.modes.ModeGate; docs/modes.md).
        self.modes = ModeGate(
            self.plan, lambda: self.supervisor, self._event, idle=self.config.mode_idle
        )
        if self.config.abort_policy not in ("abort", "stop"):
            raise ValueError(f"abort_policy {self.config.abort_policy!r}")
        cfg = self.config
        if cfg.fau_autofocus_policy not in FOCUS_POLICIES:
            raise ValueError(
                f"fau_autofocus_policy {cfg.fau_autofocus_policy!r}: one of {FOCUS_POLICIES}"
            )
        #: The focus-model value guards (main and FAU autofocus).
        self.focus_guards = ValueGuards(
            cfg.focus_value_min_temp,
            cfg.focus_value_max_temp,
            cfg.focus_value_zero_invalid,
            cfg.focus_value_stale_after,
        )
        #: The FAU focus prediction and skip decision (docs/autofocus.md).
        self.fau_focus = FauFocusPredictor(
            models={
                n: u.fau_focus_model for n, u in self.units.items() if u.fau_focus_model is not None
            },
            sigma=SigmaModel(
                cfg.fau_autofocus_sigma_s0,
                cfg.fau_autofocus_sigma_per_hour,
                cfg.fau_autofocus_sigma_per_sinalt,
                cfg.fau_autofocus_sigma_per_m1,
            ),
            guards=self.focus_guards,
            max_sigma=cfg.fau_autofocus_max_sigma,
            max_anchor_age=cfg.fau_autofocus_max_anchor_age,
            max_idle=cfg.fau_autofocus_max_idle,
            focuser_tolerance=cfg.fau_autofocus_focuser_tolerance,
            max_consecutive_skips=cfg.fau_autofocus_max_consecutive_skips,
        )
        self.focus_drift = FocusDriftMonitor(
            ratio=cfg.focus_drift_ratio,
            window=cfg.focus_drift_window,
            percentile=cfg.focus_drift_percentile,
            interval=cfg.focus_drift_interval,
        )
        self.registry.subscribe(self._focus_value_seen)
        self.generation = 0
        self.quarantined = False
        #: Every telescope gave up for the night.
        self.gave_up = False
        self.frames: list[dict[str, Any]] = []
        self.cleanups: list[CleanupReport] = []
        self.startup_cleanup: CleanupReport | None = None
        #: Every preemption carried out: telescope, policy, latency (s from
        #: ``preempt()`` to the observation stopped and the camera safe).
        self.preemptions: list[dict[str, Any]] = []
        self._gen: _Generation | None = None
        #: Observation tasks that ignored cancellation (fenced; kept referenced).
        self._orphans: set[asyncio.Task] = set()
        #: Operator parks of telescopes not observing in a generation
        #: (:meth:`request_park`), by telescope.
        self._side_parks: dict[str, asyncio.Task] = {}
        self._wire_pointing()
        hook = getattr(self.plan, "set_preempt_callback", None)
        if hook is not None:
            hook(self.preempt)
        hook = getattr(self.plan, "set_operator_hooks", None)
        if hook is not None:
            hook(
                park=self.request_park,
                clear_spectrograph=self.clear_spectrograph,
                enable_rotator_home=self.enable_rotator_home,
                readmit=self.readmit,
            )

    def preempt(self, telescope: str, policy: str, reason: str = "") -> bool:
        """Ask ``telescope`` to stop its current observation (module doc).

        Returns whether the request was accepted: refused (False, and a
        ``preempt_refused`` event) unless a generation is running with its
        lease unrevoked and the telescope is working in it. Raises
        :class:`ValueError` for an unknown telescope or policy. Non-blocking;
        the stop happens in the telescope's task. A stronger policy upgrades a
        pending weaker one.
        """
        unit = self.units.get(telescope)
        gen = self._gen
        if unit is None or policy not in PREEMPT_POLICIES:
            raise ValueError(f"preempt({telescope!r}, {policy!r})")
        why = None
        if self.quarantined:
            why = "quarantined"
        elif gen is None:
            why = "no generation (enclosure closed)"
            # In the closed phase: make the telescope ask its plan again now.
            unit.wake.set()
        elif gen.revoked or (gen.lease is not None and gen.lease.revoked.is_set()):
            why = "lease revoked"
        elif telescope not in gen.working:
            why = "telescope not working (backoff, done or gave up)"
        if why is not None:
            self._event("preempt_refused", telescope=telescope, policy=policy, why=why)
            return False
        old = unit.preempt_policy
        if old is None or PREEMPT_POLICIES.index(policy) > PREEMPT_POLICIES.index(old):
            unit.preempt_policy = policy
            unit.preempt_reason = reason
            if old is None:
                unit.preempt_t = time.monotonic()
        self._event(
            "preempt_requested",
            gen=gen.gen,
            telescope=telescope,
            policy=unit.preempt_policy,
            reason=reason,
        )
        unit.wake.set()
        return True

    def request_park(self, telescope: str, reason: str = "") -> bool:
        """Park ``telescope`` now (the observer console's ``park``, through
        :class:`~robofast.console.hold.OperatorHold`, which also holds
        it and stops its observation). Only that mount moves: never the
        roof, never the lease. Its telescope task parks it as soon as its
        observation has stopped, with its own grant (so the generation's
        fence covers it). A telescope that is not observing in a generation
        is parked in the background, with a grant of its own
        (:meth:`_park_outside`): ``AtPark`` is read and, if it is not
        parked, it is (night 2026-12-14/15: a telescope homed by hand was
        taken for parked by the last cleanup, and the lease deadlocked).
        Never one under an operator's manual control. Returns whether the
        request was taken."""
        unit = self.units.get(telescope)
        if unit is None:
            raise ValueError(f"request_park({telescope!r})")
        gen = self._gen
        if gen is None or gen.revoked or telescope not in gen.working:
            if self._under_manual(unit):
                self._event(
                    "park_requested", telescope=telescope, reason=reason, pending=False,
                    why="under manual control: not parked",
                )  # fmt: skip
                return False
            running = self._side_parks.get(telescope)
            self._event(
                "park_requested",
                telescope=telescope,
                reason=reason,
                pending=False,
                why="not observing: parking it now unless it is parked",
            )
            if running is None or running.done():
                self._side_parks[telescope] = asyncio.create_task(
                    self._operator_park_outside(unit, reason or "operator"),
                    name=f"{self.name}-{telescope}-park",
                )
            return True
        unit.park_requested = reason or "operator"
        self._event("park_requested", telescope=telescope, reason=reason, pending=True)
        unit.wake.set()
        return True

    def enable_rotator_home(self, telescope: str, operator: str, reason: str) -> bool:
        """The operator's re-enable of automatic rotator homing for
        ``telescope`` after a home that failed or did not fix the sky PA
        (:mod:`robofast.rotator_home_guard`). Logged and on the timeline.
        Returns whether it had been disabled."""
        if telescope not in self.units:
            raise ValueError(f"enable_rotator_home({telescope!r})")
        guard = self.rotator_home_guard
        if guard is None:
            raise ValueError("rotator homing has no guard file (rotator_home_state)")
        was = guard.enable(telescope, operator, reason)
        log.warning(
            "%s: rotator homing re-enabled by %s: %s (was disabled: %s)",
            telescope, operator, reason, was,
        )  # fmt: skip
        self._event(
            "rotator_home_enabled",
            telescope=telescope,
            operator=operator,
            reason=reason,
            was_disabled=was,
            level="warning",
        )
        self.units[telescope].rotator_home_done = False
        return was

    def clear_spectrograph(self, operator: str = "", reason: str = "") -> bool:
        """The operator's clear of a spectrograph marked down (module doc)."""
        was = self.spectrograph_down
        self._spectrograph_up(f"cleared by {operator or 'an operator'}: {reason}")
        return was is not None

    # -- spectrograph health ------------------------------------------------

    def _spectrograph_ok(self) -> None:
        self.spectrograph_failures = 0

    def _spectrograph_fault(self, gen: int, telescope: str, error: str) -> None:
        """A spectrograph fault (not the telescope's): count it; mark the
        spectrograph down after ``spectrograph_max_failures`` in a row."""
        self.spectrograph_failures += 1
        self._event(
            "spectrograph_error",
            gen=gen,
            telescope=telescope,
            error=error,
            failures=self.spectrograph_failures,
            level="warning",
        )
        log.error("%s: spectrograph: %s", self.name, error)
        if (
            self.spectrograph_down is None
            and self.spectrograph_failures >= self.config.spectrograph_max_failures
        ):
            self._spectrograph_mark_down(
                f"{self.spectrograph_failures} faults in a row; last: {error}"
            )

    def _spectrograph_mark_down(self, why: str) -> None:
        self.spectrograph_down = why
        self._event("spectrograph_down", why=why, level="critical")
        log.critical("%s: spectrograph marked down: %s", self.name, why)
        self._tell_plan_spectrograph(False, why)
        if self._spec_recovery is None or self._spec_recovery.done():
            try:
                self._spec_recovery = asyncio.get_running_loop().create_task(
                    self._spectrograph_recovery(), name=f"{self.name}-spectrograph-recovery"
                )
            except RuntimeError:
                self._spec_recovery = None  # no loop (a synchronous test)

    def _spectrograph_up(self, why: str) -> None:
        if self.spectrograph_down is None:
            return
        self.spectrograph_down = None
        self.spectrograph_failures = 0
        self._event("spectrograph_up", why=why)
        log.warning("%s: spectrograph up again: %s", self.name, why)
        self._tell_plan_spectrograph(True, why)
        task = self._spec_recovery
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        self._spec_recovery = None
        for unit in self.units.values():
            unit.wake.set()  # an idle telescope may lead a spectrum again

    def _tell_plan_spectrograph(self, available: bool, why: str) -> None:
        hook = getattr(self.plan, "set_spectrograph_available", None)
        if hook is None:
            return
        try:
            hook(available, why)
        except Exception:
            log.exception("%s: plan.set_spectrograph_available", self.name)

    async def _spectrograph_recovery(self) -> None:
        """While the spectrograph is down: check it every
        ``spectrograph_recovery_interval`` (its status, read fresh, answers
        with no alarms and no job stuck); with ``spectrograph_auto_recover``
        a passing check marks it up."""
        cfg = self.config
        me = asyncio.current_task()
        delay = cfg.spectrograph_recovery_interval
        # Also ends once it is no longer the current check, even if its
        # cancel was lost (robofast.cancel).
        while self.spectrograph_down is not None and self._spec_recovery is me:
            await asyncio.sleep(delay)
            delay = cfg.spectrograph_recovery_interval
            if self.spectrograph is None or self._spec_recovery is not me:
                return
            # A fresh status reads every sensor first (KiwiSpecRemote's
            # refresh_timeout, longer than its plain timeout).
            bound = max(
                cfg.spectrum_poll + 30.0,
                float(getattr(self.spectrograph, "refresh_timeout", 0.0)) + 5.0,
            )
            try:
                st = await asyncio.wait_for(self.spectrograph.status(refresh=True), bound)
            except Exception as exc:
                self._event("spectrograph_check", ok=False, error=repr(exc))
                continue
            alarms = list(st.get("alarms") or [])
            ok = not alarms
            self._event("spectrograph_check", ok=ok, alarms=alarms[:5])
            if ok and cfg.spectrograph_auto_recover:
                self._spectrograph_up("recovery check passed")
                return
            if not ok and await self._spectrograph_restart(st):
                delay = 0.0  # check again at once: the hook waited for it

    async def _spectrograph_restart(self, st: dict[str, Any]) -> bool:
        """The restart rung (module doc, "Spectrograph health"), after a
        failed check whose status ``st`` says the spectrograph PC's server
        is unreachable (``server_unreachable``). True if the hook ran and
        succeeded (then check again at once)."""
        r = self.spectrograph_restart
        why = st.get("server_unreachable")
        if r is None or not why:
            return False  # no rung, or an alarm the server itself reports
        job = st.get("job") or {}
        if st.get("busy") or job.get("state") in _JOB_ACTIVE:
            log.warning("%s: spectrograph restart not now: it is busy", self.name)
            return False
        n = len(self.spectrograph_restarts)
        if n and time.monotonic() - self.spectrograph_restarts[-1] < r.min_interval:
            return False  # the last one may yet bring it back
        if n >= r.max_restarts:
            if not self._spec_restarts_escalated:
                self._spec_restarts_escalated = True
                self._event(
                    "spectrograph_restart_exhausted",
                    why=str(why)[:300],
                    restarts=n,
                    max_restarts=r.max_restarts,
                    level="critical",
                )
                log.critical(
                    "%s: the spectrograph PC's server is unreachable and its %d restart(s)"
                    " tonight are used up: a person must restart it",
                    self.name,
                    n,
                )
            return False
        self.spectrograph_restarts.append(time.monotonic())
        self._night_spectrograph()
        log.warning(
            "%s: restarting the spectrograph PC's server (%d/%d): %s",
            self.name,
            n + 1,
            r.max_restarts,
            why,
        )
        t0 = time.monotonic()
        # Shielded: a restart is never left halfway (killed, not started).
        task = asyncio.ensure_future(self.restart_hook(r.hook, r.timeout))
        try:
            out = await shielded(task)
        except Exception as exc:
            self._event(
                "spectrograph_restart",
                ok=False,
                n=n + 1,
                why=str(why)[:300],
                error=str(exc)[-300:],
                seconds=round(time.monotonic() - t0, 1),
                level="alarm",
            )
            return False
        self._event(
            "spectrograph_restart",
            ok=True,
            n=n + 1,
            why=str(why)[:300],
            output=str(out)[-300:],
            seconds=round(time.monotonic() - t0, 1),
            level="warning",
        )
        await asyncio.sleep(r.settle)
        return True

    def _event(self, what: str, **detail: Any) -> None:
        self.timeline.event(self.name, what, **detail)
        if what in NIGHT_EVENTS and getattr(self, "night_state", None) is not None:
            unit = self.units.get(str(detail.get("telescope")))
            if unit is not None:
                why = detail.get("reason") or detail.get("error")
                if why is None and what == "giving_up":
                    why = f"{detail.get('errors')} errors in a row"
                self._night_changed(unit, str(why or what))

    def alarm(self, telescope: str, text: str) -> None:
        """Raise an alarm about ``telescope`` (status snapshot, console, notifier)."""
        unit = self.units.get(telescope)
        if unit is not None and text not in unit.alarms:
            unit.alarms.append(text)
        log.error("%s: %s", telescope, text)
        self._event("alarm", telescope=telescope, text=text, level="alarm")

    @property
    def needs_operator(self) -> bool:
        """Quarantined, or some telescope gave up or had its camera
        disabled in this run: an operator should look. (Restored from an
        earlier run of the night, module doc "The night's decisions": that
        run reported it.)"""
        return self.quarantined or any(
            (u.gave_up and "gave_up" not in u.restored)
            or (u.sitting_out is not None and "sitting_out" not in u.restored)
            or (u.camera_disabled is not None and "camera_disabled" not in u.restored)
            for u in self.units.values()
        )

    # -- main loop --------------------------------------------------------

    def _wire_pointing(self) -> None:
        """Pointing models: their alarms to :meth:`alarm`, their frames from
        the frame pipeline."""
        for u in self.units.values():
            if u.pointing is not None:
                u.pointing.on_alarm = lambda text, u=u: self.alarm(u.name, text)
                if self.imaging is not None:
                    self.imaging.pointing[u.name] = u.pointing
            if u.pa_calibration is not None and self.imaging is not None:
                self.imaging.pa_stores[u.name] = u.pa_calibration.store
            if u.recovery is not None:
                u.recovery.alarm = lambda text, u=u: self.alarm(u.name, text)
                u.recovery.event = lambda what, u=u, **kw: self._event(what, telescope=u.name, **kw)
                u.recovery.on_cycle = lambda kind, u=u: self._night_cycle(u, kind)
                u.recovery.on_failed_cycles = lambda kind, n, u=u: self._night_failed_cycles(
                    u, kind, n
                )
            if u.guider is not None and hasattr(u.guider, "on_alarm"):
                # The guider's forwarded alarms (offset_high: docs/guider.md).
                u.guider.on_alarm = lambda text, u=u: self.alarm(u.name, text)
            if u.cooling is not None:
                u.cooling.alarm = lambda text, u=u: self.alarm(u.name, text)
                u.cooling.event = lambda what, u=u, **kw: self._event(what, telescope=u.name, **kw)

    async def run(self) -> None:
        self._wire_pointing()
        self._restore_night()
        board = None
        if self._shared():
            board = asyncio.create_task(self._site_board(), name=f"{self.name}-site-board")
        try:
            await self._run()
        finally:
            await stop_task(board, self.config.cancel_ack_timeout)
            task, self._spec_recovery = self._spec_recovery, None
            await stop_task(task, self.config.cancel_ack_timeout)
            await stop_tasks(list(self._side_parks.values()), self.config.cancel_ack_timeout)
            await self._stop_escalations()

    async def _run(self) -> None:
        await self._shadow_start()
        self._hook_cooling()
        await self._recover()
        await self._start_cooling()
        while await self._wait_for_a_telescope():
            if not await self._closed_phase():
                if self.quarantined:
                    return
                continue
            lease = await self._request_lease()
            if lease is None:
                continue  # withdrawn: no light work left (the closed phase decides)
            self.generation += 1
            gen = None
            self._site_open = True
            try:
                gen = await self._run_generation(self.generation, lease)
            finally:
                self._site_open = False
                if self.quarantined:
                    lease.quarantine()
                    self._event("lease_held_quarantined", lease=lease.id)
                else:
                    lease.release()
                    self._event("lease_released", lease=lease.id)
            if self.quarantined:
                return
            # The enclosure stays closed for a full backoff (module doc).
            for name in gen.backing_off:
                unit = self.units[name]
                unit.retry_at = max(unit.retry_at, time.monotonic() + self.config.error_backoff)

    async def _shadow_start(self) -> None:
        """While the mode commands nothing (``shadow``) or is not known yet,
        do not start: the startup cleanup would park the telescopes. Log what
        the plan would do meanwhile (docs/modes.md)."""
        told = False
        while (observe := await self.modes.update(force=True)) in ("shadow", "unknown"):
            if not told:
                self._event("startup_held", mode=self.modes.mode, observe=observe)
                told = True
            for u in self.units.values():
                await self.modes.shadow(u.name)
            await asyncio.sleep(self.config.mode_idle)

    def _hook_cooling(self) -> None:
        """Each cooled camera's owner sets its cooler on every fresh
        connection (its ``on_connect``; docs/cooling.md). Once the mode lets
        the sequencer command (not in shadow), before the startup cleanup."""
        for u in self.units.values():
            if u.cooling is not None and u.camera_disabled is None:
                u.camera.on_connect = u.cooling.on_connect

    async def _start_cooling(self) -> None:
        """Touch each cooled camera the startup has not connected yet, so
        it starts cooling now rather than at its first frame
        (docs/cooling.md). A camera that does not answer is logged; its
        first command tries again."""
        # Not a camera disabled for the night (module doc, "The night's
        # decisions"): nothing more is asked of it tonight.
        units = [
            u for u in self.units.values() if u.cooling is not None and u.camera_disabled is None
        ]

        async def touch(u: TelescopeUnit) -> None:
            assert u.cooling is not None
            if u.cooling.applied_at is not None or u.cooling.unsupported is not None:
                return  # the startup cleanup connected it: the hook ran
            grant = u.camera.grant(f"{self.name}/cooling")
            try:
                if u.camera.connected:
                    await u.cooling.apply(grant, "startup")
                else:
                    await grant.get("CoolerOn")  # connects: the hook sets the cooler
            except (DeviceError, TimeoutError) as exc:
                log.warning("%s: %s: camera cooling at startup: %r", self.name, u.name, exc)
                self._event("cooling_start_failed", telescope=u.name, error=repr(exc)[:200])
            finally:
                grant.revoke("cooling started")

        if units:
            await asyncio.gather(*(touch(u) for u in units))

    async def _cooling_check(
        self, state: _Generation, unit: TelescopeUnit, cam: Grant, *, light: bool
    ) -> CoolingStatus | None:
        """Before an exposure: :meth:`CameraCooling.check` (a cooler found off
        back on; a light frame waits, bounded, for the CCD to settle); the
        result goes in the frame's header (``COOLOK``). Never fails the
        exposure: a camera that cannot answer fails at ``StartExposure``."""
        assert unit.cooling is not None
        try:
            status = await unit.cooling.check(cam, wait=light)
        except DeviceError as exc:
            log.warning("%s: %s: cooling check: %s", self.name, unit.name, exc)
            self._event(
                "cooling_check_failed", gen=state.gen, telescope=unit.name, error=str(exc)[:200]
            )
            return None
        if status is not None and self.imaging is not None:
            self.imaging.registry.publish(
                f"{unit.name}.camera.cool_ok",
                status.settled,
                max_age=1800.0,
                keyword="COOLOK",
                comment="CCD within tolerance of its setpoint",
            )
        return status

    async def _wait_for_a_telescope(self) -> bool:
        """Wait until some telescope may observe; False when none ever will.
        A telescope sitting out keeps the night going (the enclosure stays
        closed while nobody is usable): it is checked here when due, and
        rejoins when its check passes (module doc, "Sitting out")."""
        while True:
            active = [u for u in self.units.values() if u.active]
            if not active:
                if all(u.gave_up for u in self.units.values()):
                    self.gave_up = True
                    self._event("night_over", why="every telescope gave up", level="critical")
                else:
                    self._event("plan_exhausted")
                return False
            due = [u for u in active if self._sit_out_due(u)]
            if not due:
                if all(u.sitting_out is not None and u.sit_out_dark_only for u in active):
                    # Only dark work left, every telescope out (a calibration
                    # run): end the run; the next run checks them again.
                    self._event(
                        "sitting_out_dark_only",
                        telescopes=[u.name for u in active],
                        level="warning",
                    )
                    return False
                break
            for u in due:
                await self._sit_out_check(u)
        for u in active:
            u.rejoin.clear()
        wait = min(u.retry_at for u in active) - time.monotonic()
        if wait > 0:
            out = [u.name for u in active if u.sitting_out is not None]
            if out and len(out) == len(active):
                self._event("all_sitting_out", telescopes=out, seconds=wait)
            else:
                self._event("error_backoff", seconds=wait)
            # An escalation ending sooner (rejoins or drops), or a readmit,
            # wakes it.
            await _wait_any([u.rejoin for u in active], wait)
        return True

    # -- the closed phase ---------------------------------------------------

    async def _closed_phase(self) -> bool:
        """Ask the plan, without a lease, what each telescope would do now
        (module doc). True: some telescope has light work; request a lease.
        False: dark frames were taken, telescopes finished or went into a
        backoff, or an idle wait ended; the caller re-evaluates."""
        now = time.monotonic()
        ready = [u for u in self.units.values() if u.usable and u.retry_at <= now]
        if not ready:
            return False
        for u in ready:
            u.wake.clear()
        answers: dict[str, Observation | Idle] = {}
        for u in ready:
            answer = await self._peek(u)
            if answer is not None:
                answers[u.name] = answer
        if any(isinstance(a, Observation) and a.light for a in answers.values()):
            return True
        if any(isinstance(a, Idle) and a.hold_open for a in answers.values()):
            # The next shared spectrum is near: open and wait for it there
            # (docs/kiwispec.md, "Shared sessions").
            return True
        darks = [self.units[n] for n, a in answers.items() if isinstance(a, Observation)]
        if darks:
            self.generation += 1
            await self._run_generation(self.generation, None, darks)
            return False
        idle = [a.seconds for a in answers.values() if isinstance(a, Idle)]
        if idle:
            seconds = max(0.0, min(idle))
            # A telescope sitting out is checked on time (module doc).
            out = [u.retry_at for u in self.units.values() if u.active and u.sitting_out]
            if out:
                seconds = max(0.0, min(seconds, min(out) - time.monotonic()))
            self._event("closed_idle", seconds=seconds, telescopes=sorted(answers))
            await _wait_any([self.units[n].wake for n in answers], seconds)
        return False

    async def _request_lease(self) -> OpenLease | None:
        """``request_open``, withdrawn (None) once no telescope has light work
        (module doc, "The closed phase")."""
        started = time.monotonic()
        tried: set[str] = set()  # parked while waiting (once each per wait)
        request = asyncio.ensure_future(
            self.supervisor.request_open(self.name, excused=self._excused())
        )
        try:
            while True:
                done, _ = await asyncio.wait({request}, timeout=self.config.lease_wait_recheck)
                if done:
                    return request.result()
                wanted = await self._light_wanted()
                waited = round(time.monotonic() - started)
                if request.done():
                    return request.result()  # granted while the plan was asked
                if not wanted:
                    self._event("lease_request_withdrawn", seconds=waited, why="no light work")
                    break
                self._event("lease_waiting", seconds=waited, telescopes=wanted)
                await self._park_while_waiting(tried)
        except BaseException:
            await self._withdraw(request)
            raise
        await self._withdraw(request)
        return None

    def _excused(self) -> dict[str, str]:
        """Telescopes out of the night (sitting out or given up), name -> why:
        the supervisor does not wait for one of them it cannot read before it
        grants a lease (n20261230: T1's PC down kept T2 closed all night)."""
        out: dict[str, str] = {}
        for u in self.units.values():
            if u.gave_up:
                out[u.name] = "gave up"
            elif u.sitting_out is not None:
                out[u.name] = f"sitting out: {u.sitting_out}"
        return out

    async def _withdraw(self, request: asyncio.Future[OpenLease]) -> None:
        """Cancel a lease request; a lease it was granted anyway is released."""
        request.cancel()
        # LeaseSource.request_open is cancel-safe: it ends at once.
        await asyncio.wait({request}, timeout=self.config.cancel_ack_timeout)
        if not request.done() or request.cancelled():
            return
        if request.exception() is None:
            lease = request.result()
            lease.release()
            self._event("lease_released", lease=lease.id, why="request withdrawn")

    async def _light_wanted(self) -> list[str]:
        """The telescopes whose plan has light work now (asked as in the
        closed phase; a plan with no ``peek`` gets its answer back)."""
        now = time.monotonic()
        wanted = []
        for u in self.units.values():
            if u.usable and u.retry_at <= now:
                answer = await self._peek(u)
                if isinstance(answer, Observation) and answer.light:
                    wanted.append(u.name)
        return wanted

    async def _peek(self, unit: TelescopeUnit) -> Observation | Idle | None:
        """What ``unit``'s plan would do now, with no generation running.
        None: nothing more tonight (the unit is finished), or a plan error
        (the unit backs off, or gives up)."""
        try:
            answer, taken = await asyncio.wait_for(self._ask_peek(unit), self.config.plan_timeout)
        except Exception as exc:
            self._closed_error(unit, f"planning: {exc!r}")
            return None
        if taken and isinstance(answer, Observation):
            self._give_back(unit, answer)
        if answer is None:
            unit.finished = True
            self._event("telescope_done", gen=None, telescope=unit.name)
        return answer

    async def _ask_peek(self, unit: TelescopeUnit) -> tuple[Observation | Idle | None, bool]:
        """``plan.peek``, or, for a plan without it, ``next_observation``.
        Also returns whether the answer was taken from the plan (then an
        observation must be observed or given back)."""
        if getattr(self.plan, "peek", None) is not None:
            return self._prepare(await self.modes.peek(unit.name)), False
        return self._prepare(await self.modes.next_observation(unit.name)), True

    def _prepare(self, answer: Any) -> Any:
        """A plan's answer as the sequencer takes it: a config-defined
        sequence (docs/sequences.md) is light or dark as its definition
        says, whatever the plan set."""
        if isinstance(answer, Observation) and answer.kind == "sequence":
            try:
                seq = self._sequence_for(answer)
            except ValueError:
                seq = None  # refused when it runs, before anything moves
            if seq is not None and answer.light != seq.light:
                answer.light = seq.light
        return answer

    def _give_back(self, unit: TelescopeUnit, obs: Observation) -> None:
        """Return an observation taken but not started (reported
        ``interrupted`` with no frames, so the plan re-queues it): the next
        generation asks the plan afresh rather than act on a stale answer."""
        self._event("observation_returned", telescope=unit.name, target=obs.name)
        self._report(unit, obs, "interrupted", [])

    def _closed_error(self, unit: TelescopeUnit, error: str) -> None:
        """A plan error with no generation running: nothing to make safe."""
        cfg = self.config
        unit.consecutive_errors += 1
        self._event(
            "telescope_error",
            gen=None,
            telescope=unit.name,
            error=error,
            errors=unit.consecutive_errors,
        )
        log.error("%s: %s: %s", self.name, unit.name, error)
        if self._count_error(unit, error) >= cfg.max_consecutive_errors:
            self._repeated_error(unit, "telescope", error, [])
        else:
            unit.retry_at = time.monotonic() + cfg.error_backoff
            self._event("telescope_backoff", telescope=unit.name, seconds=cfg.error_backoff)

    async def _recover(self) -> None:
        """Clean up after a crashed predecessor before the first lease (see
        the module doc)."""
        poll = self.config.recover_poll
        while True:
            state = await self.supervisor.lease_status()
            mine = state is not None and state["holder"] == self.name
            if mine and state["live"]:
                await asyncio.sleep(poll)  # not lapsed yet, or a twin observing
            elif self.startup_cleanup is None:
                self.startup_cleanup = await self._cleanup(0, "startup_cleanup")
            elif not mine:
                return
            elif state["quarantined"]:
                self._event("predecessor_quarantined", lease=state["id"], level="critical")
                return  # request_open waits until an operator clears it
            else:
                try:
                    if await self.supervisor.recover(state["id"], self.name):
                        self._event("lease_recovered", lease=state["id"])
                    return
                except RecoveryRefused as exc:
                    log.info("%s: recovery of lease #%d: %s", self.name, state["id"], exc)
                    await asyncio.sleep(poll)

    async def _renew(self, lease: OpenLease) -> None:
        while True:
            await asyncio.sleep(self.config.lease_renew_interval)
            lease.renew()

    async def _run_generation(
        self, gen: int, lease: OpenLease | None, units: list[TelescopeUnit] | None = None
    ) -> _Generation:
        """One generation: under ``lease``, or, with None, a closed one (dark
        frames only, for ``units``)."""
        if units is None:
            units = [u for u in self.units.values() if u.active]
        holder = f"{self.name}/{'closed' if lease is None else 'observe'}#{gen}"
        grants = {u.name: (u.telescope.grant(holder), u.camera.grant(holder)) for u in units}
        state = _Generation(gen, lease, {u.name for u in units})
        state.filterwheels = {
            u.name: u.filterwheel.grant(holder) for u in units if u.filterwheel is not None
        }
        state.calstages = {
            u.name: u.calstage.grant(holder) for u in units if u.calstage is not None
        }
        state.lamps = {u.name: u.lamps.grant(holder) for u in units if u.lamps is not None}
        state.focusers = {u.name: u.focuser.grant(holder) for u in units if u.focuser is not None}
        state.rotators = {u.name: u.rotator.grant(holder) for u in units if u.rotator is not None}
        if self.spectrograph is not None:
            state.spectrograph = _SpecGate(self.spectrograph)
        fence = (
            *(g for pair in grants.values() for g in pair),
            *state.filterwheels.values(),
            *state.calstages.values(),
            *state.lamps.values(),
            *state.focusers.values(),
            *state.rotators.values(),
        )
        self._gen = state
        what = "closed_start" if lease is None else "observe_start"
        self._event(what, gen=gen, telescopes=[u.name for u in units])
        task = asyncio.create_task(
            self._observe_all(state, units, grants), name=f"{self.name}-observe-{gen}"
        )
        waits: set[asyncio.Future] = {task}
        renew = revoked = None
        if lease is not None:
            renew = asyncio.create_task(self._renew(lease), name=f"{self.name}-renew-{gen}")
            revoked = asyncio.create_task(lease.revoked.wait())
            waits.add(revoked)
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            if not task.done():
                assert lease is not None
                if state.spectrograph is not None:
                    state.spectrograph.revoke(f"cancelled: {lease.revoke_reason}")
                await self._cancel_observe(
                    gen, task, (*fence, *state.extra_grants), lease.revoke_reason
                )
            else:
                exc = None if task.cancelled() else task.exception()
                if exc is not None:
                    outcome = "error"
                elif state.revoked:
                    outcome = "revoked"  # stopped at lease.wait_open()
                elif state.idle_release.is_set():
                    outcome = "idle"
                else:
                    outcome = "error" if state.errors else "complete"
                self._event(
                    "observe_finished", gen=gen, outcome=outcome, error=repr(exc) if exc else None
                )
        finally:
            self._gen = None  # no preemption from here on
            helpers = [t for t in (renew, revoked) if t is not None]
            for t in helpers:
                t.cancel()
            await asyncio.gather(*helpers, return_exceptions=True)
            if not task.done():  # we ourselves are being cancelled
                if state.spectrograph is not None:
                    state.spectrograph.revoke("sequencer stopping")
                await self._cancel_observe(
                    gen, task, (*fence, *state.extra_grants), "sequencer stopping"
                )
            for g in (*fence, *state.extra_grants):
                g.revoke("generation over")
            if state.spectrograph is not None:
                state.spectrograph.revoke("generation over")
            for spec in state.spectra.values():
                spec.done.set()
            report = await self._cleanup(gen)
            self.cleanups.append(report)
        return state

    async def _cancel_observe(
        self, gen: int, task: asyncio.Task, grants: tuple[Grant, ...], reason: str | None
    ) -> None:
        self._event("cancel_requested", gen=gen, reason=reason)
        for g in grants:  # fence first, so nothing slips out while cancelling
            g.revoke(f"cancelled: {reason}")
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=self.config.cancel_ack_timeout)
        if not done:
            self.quarantined = True
            self._event("cancel_not_acknowledged", gen=gen, level="critical")
            log.critical("%s: observe task %d ignored cancellation", self.name, gen)
            return
        if not task.cancelled() and task.exception() is not None:
            outcome = f"error during cancel: {task.exception()!r}"
        else:
            outcome = "cancelled"
        self._event("observe_finished", gen=gen, outcome=outcome)

    # -- observing --------------------------------------------------------

    async def _observe_all(
        self,
        state: _Generation,
        units: list[TelescopeUnit],
        grants: dict[str, tuple[Grant, Grant]],
    ) -> None:
        async with asyncio.TaskGroup() as tg:
            for u in units:
                tel, cam = grants[u.name]
                tg.create_task(
                    self._telescope(state, u, tel, cam), name=f"{self.name}-{u.name}-{state.gen}"
                )

    async def _telescope(
        self, state: _Generation, unit: TelescopeUnit, tel: Grant, cam: Grant
    ) -> None:
        """One telescope's share of a generation. Never raises (but for
        cancellation): its errors are its own (module doc)."""
        try:
            while await self._wait_out_backoff(state, unit):
                if state.idle_release.is_set():
                    return  # every telescope idle: the generation is ending
                if unit.hold_until > time.monotonic():
                    await self._target_hold(state, unit)
                    if state.idle_release.is_set():
                        return
                # A preemption asked for before this point is served by the
                # plan's answer (a ToO is already queued there).
                unit.preempt_policy = None
                unit.wake.clear()
                if self.config.rotator_home:
                    await self._rotator_home_if_needed(state, unit, tel)
                if not unit.capabilities_told:
                    await self._tell_capabilities(state, unit, tel)
                try:
                    obs = None
                    if state.closed:
                        # Dark frames only: leave as soon as the next is not one.
                        nxt, taken = await asyncio.wait_for(
                            self._ask_peek(unit), self.config.plan_timeout
                        )
                        if not (isinstance(nxt, Observation) and not nxt.light):
                            if taken and isinstance(nxt, Observation):
                                self._give_back(unit, nxt)
                            return
                        if taken:
                            obs = nxt
                    if obs is None:
                        obs = self._prepare(
                            await asyncio.wait_for(
                                self.modes.next_observation(unit.name), self.config.plan_timeout
                            )
                        )
                except Exception as exc:
                    await self._telescope_failed(state, unit, tel, cam, f"planning: {exc!r}")
                    continue
                if obs is None:
                    unit.finished = True
                    unit.idle_since = None
                    self._event("telescope_done", gen=state.gen, telescope=unit.name)
                    return
                if isinstance(obs, Idle):
                    if state.closed:
                        return  # the plan changed its mind since the peek
                    try:
                        if await self._idle(state, unit, tel, obs):
                            return  # every telescope idle: release the enclosure
                    except (LeaseRevoked, GrantRevoked):
                        state.revoked = True
                        return
                    except Exception as exc:
                        await self._telescope_failed(state, unit, tel, cam, f"idle: {exc!r}")
                    continue
                unit.idle_since = None
                if state.closed and obs.light:
                    self._give_back(unit, obs)  # the plan changed its mind
                    return
                unit.attempt = (obs.name, time.monotonic())
                if self._spectrograph_refuses(unit, obs):
                    self._spectrograph_skip(state, unit, obs)
                    continue
                taken: list[Any] = []
                try:
                    await self._observe_preemptible(state, unit, tel, cam, obs, taken)
                except asyncio.CancelledError:
                    self._report(unit, obs, "interrupted", taken)
                    raise
                except (LeaseRevoked, GrantRevoked):
                    # Stopped from outside; the generation is ending.
                    self._report(unit, obs, "interrupted", taken)
                    state.revoked = True
                    return
                except Preempted:
                    self._report(unit, obs, "interrupted", taken)
                except _RemoteSpectrumLost as exc:
                    self._report(unit, obs, "interrupted", taken)
                    self._event(
                        "spectrum_remote_lost", gen=state.gen, telescope=unit.name, why=str(exc)
                    )
                except ObservationFailed as exc:
                    # Not the telescope's fault: no backoff, no park.
                    obs.failure = "target"
                    self._report(unit, obs, "failed", taken)
                    self._event(
                        "observation_failed", gen=state.gen, telescope=unit.name, error=str(exc)
                    )
                    unit.no_errors()
                except _PreemptAbortFailed as exc:
                    self._report(unit, obs, "interrupted", taken)
                    await self._telescope_failed(state, unit, tel, cam, f"preemption: {exc}")
                except _LeaderDropped as exc:
                    # Its spectrum was taken without it (module doc, "Spectra").
                    self._report(unit, obs, "complete", taken)
                    await self._telescope_failed(state, unit, tel, cam, repr(exc.error))
                except SpectrographBusy as exc:
                    # Busy with another job: re-queued, nobody's fault.
                    self._report(unit, obs, "interrupted", taken)
                    self._event(
                        "spectrograph_busy", gen=state.gen, telescope=unit.name, error=str(exc)
                    )
                except SpectrographFault as exc:
                    # The spectrograph's fault, not the telescope's: no park,
                    # no backoff, no give-up count (module doc). Re-queued
                    # by a plan that is told when the spectrograph is down;
                    # failed for one that is not (so it moves on).
                    told = getattr(self.plan, "set_spectrograph_available", None)
                    obs.failure = "spectrograph"
                    self._report(unit, obs, "interrupted" if told else "failed", taken)
                    self._spectrograph_fault(state.gen, unit.name, str(exc))
                    if self.spectrograph_down is None:
                        await asyncio.sleep(self.config.poll_interval)
                except _PreemptStuck as exc:
                    self._report(unit, obs, "interrupted", taken)
                    unit.gave_up = True
                    self._event("giving_up", telescope=unit.name, error=str(exc), level="critical")
                    return
                except FrameWriteFailed as exc:
                    # Never observe on while frames are being lost (module doc).
                    obs.failure = "telescope"
                    self._report(unit, obs, "failed", taken)
                    await self._telescope_failed(state, unit, tel, cam, f"frame writing: {exc}")
                    if not unit.gave_up:
                        unit.gave_up = True
                        self._event(
                            "giving_up", telescope=unit.name, error=str(exc), level="critical"
                        )
                except Unsupported as exc:
                    await self._unsupported(state, unit, tel, cam, obs, taken, exc)
                    continue
                except Exception as exc:
                    obs.failure = "telescope"
                    self._report(unit, obs, "failed", taken)
                    await self._telescope_failed(state, unit, tel, cam, repr(exc))
                else:
                    self._report(unit, obs, "complete", taken)
                    unit.no_errors()
                    # Every device did its part: proven (robofast/recovery.py).
                    if unit.recovery is not None:
                        unit.recovery.proven()
                unit.last_unsupported = None
        finally:
            unit.idle = unit.exposing = False
            unit.attempt = None
            state.leave(unit.name)

    async def _rotator_home_if_needed(
        self, state: _Generation, unit: TelescopeUnit, tel: Grant
    ) -> bool:
        """Home ``unit``'s rotator if its guider has confirmed that the
        rotator lost its position (``rotator_home``); True if a home ran.
        Never raises (but for cancellation and a revoked grant)."""
        cfg = self.config
        status = getattr(unit.guider, "status", None)
        if unit.rotator_home_done or status is None:
            return False
        ns = self.night_state
        if ns is not None and ns.telescope(unit.name).rotator_home is not None:
            unit.rotator_home_done = True
            return False
        guard = self.rotator_home_guard
        if guard is None:
            if not unit.rotator_home_done:
                log.warning("%s: rotator_home without a guard file: never homing", unit.name)
            unit.rotator_home_done = True
            return False
        try:
            st = await asyncio.wait_for(status(), 15.0)
        except asyncio.CancelledError:
            raise
        except Exception:
            return False  # no evidence: nothing to do
        rot = (st or {}).get("rotation") or {}
        evidence = rot.get("evidence")
        if not evidence:
            return False
        theta = evidence.get("theta_deg")
        streak = evidence.get("acquisitions")
        pending = guard.state(unit.name).get("pending_verify")
        why = guard.blocked(unit.name)
        if why is not None:
            unit.rotator_home_done = True
            if pending:
                # The evidence is back and the home was never verified (a
                # guider restart lost the check): it did not fix it.
                self._rotator_home_disable(
                    state.gen,
                    unit,
                    f"evidence again ({theta} deg) before the home of {pending.get('since')}"
                    " was verified",
                    "rotator_home_unverified",
                )
            else:
                self._event(
                    "rotator_home_blocked",
                    gen=state.gen,
                    telescope=unit.name,
                    theta_deg=theta,
                    why=why,
                    level="warning",
                )
            return False
        # Once a night, whatever happens next (a fragile mechanism: no retry).
        unit.rotator_home_done = True
        guard.started(unit.name)
        self._night_rotator_home(unit, f"started {self.clock().isoformat(timespec='seconds')}")
        self._event(
            "rotator_home_start",
            gen=state.gen,
            telescope=unit.name,
            theta_deg=theta,
            acquisitions=streak,
            port=unit.spectrum_port,
            level="warning",
        )
        try:
            if not await tel.get("AtPark"):
                await tel.call("Park", timeout=cfg.park_timeout)
                await self._wait_for(
                    lambda: tel.get("AtPark"), bool, cfg.park_timeout, what=_member(tel, "AtPark")
                )
            out = await tel.call(
                "Action",
                "RotatorFindHome",
                unit.spectrum_port or "",
                timeout=cfg.rotator_home_timeout,
            )
        except (LeaseRevoked, GrantRevoked):
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._night_rotator_home(unit, f"failed: {exc!r}"[:500])
            self._rotator_home_disable(
                state.gen, unit, f"home failed: {exc!r}"[:500], "rotator_home_failed"
            )
            return False
        guard.done(unit.name)
        self._night_rotator_home(unit, f"done {self.clock().isoformat(timespec='seconds')}")
        told = getattr(unit.guider, "rotator_homed", None)
        if told is not None:
            try:
                await asyncio.wait_for(told(), 15.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("%s: telling the guider of the rotator home: %r", unit.name, exc)
        self._event(
            "rotator_home_done", gen=state.gen, telescope=unit.name, result=out, theta_deg=theta
        )
        return True

    def _rotator_home_disable(self, gen: int, unit: TelescopeUnit, why: str, alarm: str) -> None:
        """Disable automatic homing for ``unit`` until an operator
        re-enables it (persistent), with an alarm-level event."""
        guard = self.rotator_home_guard
        if guard is not None:
            guard.disable(unit.name, why, alarm)
        self._event(alarm, gen=gen, telescope=unit.name, why=why, level="alarm")
        self.alarm(
            unit.name,
            f"{alarm}: {why}; automatic rotator homing disabled until an operator"
            " re-enables it (enable_rotator_home); observing goes on",
        )

    def _rotator_home_verify(self, unit: TelescopeUnit, rotation: dict[str, Any]) -> None:
        """The first acquisition after a home decides whether it fixed the
        sky PA: verified, or ``skypa_offset_changed`` and homing disabled."""
        guard = self.rotator_home_guard
        if guard is None or not guard.state(unit.name).get("pending_verify"):
            return
        gen = self._gen.gen if self._gen is not None else 0
        if rotation.get("significant"):
            self._rotator_home_disable(
                gen,
                unit,
                f"sky PA still {rotation.get('theta_vs_config_deg')}"
                f" +/- {rotation.get('sigma_deg')} deg off after the home: the FAU moved"
                " or the formula is wrong; recalibrate rotator_offset",
                "skypa_offset_changed",
            )
        else:
            guard.verified(unit.name)
            self._event(
                "rotator_home_verified",
                telescope=unit.name,
                theta_deg=rotation.get("theta_vs_config_deg"),
            )

    def _night_rotator_home(self, unit: TelescopeUnit, what: str) -> None:
        ns = self.night_state
        if ns is None:
            return
        ns.telescope(unit.name).rotator_home = what
        ns.save()

    def _spectrograph_refuses(self, unit: TelescopeUnit, obs: Observation) -> bool:
        """``obs`` needs the spectrograph and it is marked down (a member of
        another telescope's spectrum only feeds it: not refused here)."""
        handler = OBSERVATION_KINDS.get(obs.kind)
        return (
            handler is not None
            and handler.spectrograph
            and self.spectrograph_down is not None
            and not (obs.spectrum and obs.spectrum.get("leader") not in (None, unit.name))
        )

    def _spectrograph_skip(self, state: _Generation, unit: TelescopeUnit, obs: Observation) -> None:
        """An observation that needs the spectrograph while it is marked
        down (module doc, "Spectrograph health"): not tried, not another
        fault. A plan that is told (``set_spectrograph_available``) gets it
        back (``interrupted``: it holds it until the spectrograph is up); a
        fixed list (a calibration plan, a static plan) gets it
        ``unsupported``, so the telescope goes on with the rest of its list
        and the run ends rather than ask for it again and again."""
        why = f"the spectrograph is marked down: {self.spectrograph_down}"
        told = getattr(self.plan, "set_spectrograph_available", None) is not None
        if told:
            self._report(unit, obs, "interrupted", [])
        else:
            hook = getattr(self.plan, "unsupported", None)
            if hook is not None:
                try:
                    hook(unit.name, obs, why)
                except Exception:  # the plan's bug must not end this telescope's night
                    log.exception("%s: plan.unsupported(%s, %s)", self.name, unit.name, obs.name)
            self._report(unit, obs, "unsupported", [])
        self._event(
            "spectrograph_skipped",
            gen=state.gen,
            telescope=unit.name,
            target=obs.name,
            reason=why,
            requeued=told,
            level="warning",
        )
        log.warning("%s: %s: %s skipped: %s", self.name, unit.name, obs.name, why)

    def _note_attempt(
        self, unit: TelescopeUnit, obs: Observation, outcome: str, frames: int
    ) -> None:
        """The target retry guard (module doc, "A target that fails at
        once"): count a try that ended with no frame; after
        ``target_quick_failures`` of one target in a row within
        ``target_retry_window``, hold the telescope before it asks again."""
        cfg = self.config
        now = time.monotonic()
        if outcome in ("complete", "unsupported") or frames > 0:
            unit.quick_target, unit.quick_fails, unit.target_holds = None, [], 0
            return
        if unit.quick_target != obs.name:
            unit.quick_target, unit.quick_fails, unit.target_holds = obs.name, [], 0
        unit.quick_fails = [t for t in unit.quick_fails if now - t < cfg.target_retry_window]
        unit.quick_fails.append(now)
        if len(unit.quick_fails) < max(1, cfg.target_quick_failures):
            return
        seconds = min(cfg.target_retry_backoff * 2.0**unit.target_holds, cfg.target_retry_max)
        unit.target_holds += 1
        unit.quick_fails = []
        unit.hold_until = max(unit.hold_until, now + seconds)
        self._event(
            "target_hold",
            telescope=unit.name,
            target=obs.name,
            outcome=outcome,
            holds=unit.target_holds,
            seconds=seconds,
            level="warning",
        )
        log.warning(
            "%s: %s: %s ended with no frame %d times in %.0f s; holding %.0f s",
            self.name,
            unit.name,
            obs.name,
            cfg.target_quick_failures,
            cfg.target_retry_window,
            seconds,
        )

    async def _target_hold(self, state: _Generation, unit: TelescopeUnit) -> None:
        """Wait out the target retry guard's hold (still in the generation;
        a preemption, the spectrograph coming back up or the generation's
        idle release ends it early)."""
        await _wait_any([unit.wake, state.idle_release], unit.hold_until - time.monotonic())
        unit.hold_until = 0.0

    async def _unsupported(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
        exc: Unsupported,
    ) -> None:
        """``obs`` cannot be done on this telescope (module doc, "Several
        telescopes"): not its fault. Tell the plan, report it
        ``unsupported``, make the telescope ready for its next target (no
        park, no backoff, no error count) and go on."""
        reason = str(exc)
        repeat = unit.last_unsupported == obs.name
        unit.last_unsupported = obs.name
        hook = getattr(self.plan, "unsupported", None)
        if hook is not None:
            try:
                hook(unit.name, obs, reason)
            except Exception:  # the plan's bug must not end this telescope's night
                log.exception("%s: plan.unsupported(%s, %s)", self.name, unit.name, obs.name)
        self._report(unit, obs, "unsupported", taken)
        self._event(
            "observation_unsupported",
            gen=state.gen,
            telescope=unit.name,
            target=obs.name,
            reason=reason,
            level="warning",
        )
        log.warning("%s: %s cannot do %s: %s", self.name, unit.name, obs.name, reason)
        if repeat:
            # The plan ignored the report and asked again: an error, so the
            # give-up bounds it (a plan must not spin a telescope).
            await self._telescope_failed(
                state, unit, tel, cam, f"{obs.name} handed out again after unsupported: {reason}"
            )
            return
        report = CleanupReport(state.gen, [unit.name])
        if self._spec_job is not None and self._spec_job_owner == unit.name:
            await self._abort_spectrograph(f"{unit.name}: {reason}", report)
        await self._make_ready(unit.name, tel, cam, report)
        if report.errors:
            # Making it ready failed: that is the telescope's error.
            await self._telescope_failed(
                state, unit, tel, cam, f"after unsupported: {'; '.join(report.errors)}"
            )

    async def _tell_capabilities(self, state: _Generation, unit: TelescopeUnit, tel: Grant) -> None:
        """Read what the plan can use to avoid an :class:`Unsupported`
        (module doc) and tell it, once a night per telescope. A read that
        fails is left out (the runtime check stays the backstop)."""
        unit.capabilities_told = True
        if unit.camera_disabled is None:
            # A new night: a camera disabled last night is available again.
            self._tell_plan_camera(unit, True, "")
        hook = getattr(self.plan, "set_capabilities", None)
        if hook is None:
            return
        caps: dict[str, bool] = {}
        try:
            async with asyncio.timeout(10.0):
                caps["tracking_rates"] = bool(
                    await tel.get("CanSetRightAscensionRate")
                    and await tel.get("CanSetDeclinationRate")
                )
        except (DeviceError, TimeoutError) as exc:
            log.warning("%s: %s: tracking-rate capability unread: %r", self.name, unit.name, exc)
        if not caps:
            return
        self._event("capabilities", gen=state.gen, telescope=unit.name, **caps)
        try:
            hook(unit.name, caps)
        except Exception:
            log.exception("%s: plan.set_capabilities(%s)", self.name, unit.name)

    async def _idle(self, state: _Generation, unit: TelescopeUnit, tel: Grant, idle: Idle) -> bool:
        """Wait out an :class:`Idle`: stop tracking (so an idle telescope
        cannot track into a limit), stay put, until woken or timed out.
        True if every telescope has now been idle for ``idle_release_after``
        (module doc): the telescope leaves the generation."""
        if idle.hold_open:
            # Waiting for the next shared spectrum: the enclosure stays open
            # (docs/kiwispec.md, "Shared sessions").
            unit.idle_since = None
        elif unit.idle_since is None:
            unit.idle_since = time.monotonic()
        if unit.park_requested is not None:
            await self._operator_park(state, unit, tel)
        self._event(
            "telescope_idle",
            gen=state.gen,
            telescope=unit.name,
            seconds=idle.seconds,
            **({"hold_open": True} if idle.hold_open else {}),
        )
        if not await tel.get("AtPark") and await tel.get("Tracking"):
            await tel.set("Tracking", False)
        wait = max(0.0, idle.seconds)
        after = self.config.idle_release_after
        if after is not None and unit.idle_since is not None:
            release_in = unit.idle_since + after - time.monotonic()
            if release_in > 0:
                wait = min(wait, release_in)
        unit.idle = True
        try:
            await _wait_any([unit.wake, state.idle_release], wait)
        finally:
            unit.idle = False
        if state.idle_release.is_set():
            return True
        if not self._idle_release_due(state, unit):
            return False
        now = time.monotonic()
        idle_for = {n: round(now - (self.units[n].idle_since or now), 1) for n in state.working}
        self._event("idle_release", gen=state.gen, idle_for=idle_for)
        log.info("%s: every telescope idle %s: releasing the enclosure", self.name, idle_for)
        state.idle_release.set()
        return True

    def _under_manual(self, unit: TelescopeUnit) -> bool:
        """``unit`` is under an operator's manual control (the plan's
        ``manual_session``; :mod:`robofast.console.hold`): never parked
        behind the operator's back."""
        hook = getattr(self.plan, "manual_session", None)
        return hook is not None and hook(unit.name) is not None

    async def _park_outside(
        self, unit: TelescopeUnit, holder: str
    ) -> tuple[bool, bool, str | None]:
        """Park ``unit`` with no generation's grant: a grant of its own
        (``holder``), revoked when done, so nothing it sent outlives it.
        ``AtPark`` first; if not parked, ``Park`` and a wait for ``AtPark``,
        each bounded by ``park_timeout``. The mount alone moves (with the
        enclosure closed too): never the roof, the lease or another
        telescope. Returns (parked, moved, error)."""
        cfg = self.config
        tel = unit.telescope.grant(f"{self.name}/{holder}")
        moved = False
        try:
            if await tel.get("AtPark"):
                return True, False, None
            moved = True
            await tel.call("Park", timeout=cfg.park_timeout)
            await self._wait_for(
                lambda: tel.get("AtPark"), bool, cfg.park_timeout, what=_member(tel, "AtPark")
            )
            return True, True, None
        except (DeviceError, GrantRevoked, TimeoutError) as exc:
            return False, moved, repr(exc)[:300]
        finally:
            tel.revoke(f"{holder} done")

    async def _operator_park_outside(self, unit: TelescopeUnit, why: str) -> None:
        """:meth:`request_park` for a telescope not observing in a generation."""
        parked, moved, error = await self._park_outside(unit, f"operator-park:{unit.name}")
        if error is not None:
            log.error("%s: %s: operator park: %s", self.name, unit.name, error)
        self._event(
            "operator_parked",
            gen=None,
            telescope=unit.name,
            parked=parked,
            moved=moved,
            errors=[] if error is None else [f"{unit.name}: telescope park: {error}"],
            reason=why,
            level="warning" if error is not None else "info",
        )

    async def _park_while_waiting(self, tried: set[str]) -> None:
        """While a lease request waits: park every telescope of ours found
        not parked (the supervisor grants no lease until all are; night
        2026-12-14/15). Active ones out of any backoff (an escalation may be
        at work on a backed-off one), held ones too (module doc, "The closed
        phase"), never one under manual control. Once per telescope per wait
        (``tried``): a park that fails is not retried in a loop."""
        now = time.monotonic()
        for u in self.units.values():
            if u.name in tried or not u.active or u.retry_at > now or self._under_manual(u):
                continue
            running = self._side_parks.get(u.name)
            if running is not None and not running.done():
                continue  # an operator's park is under way
            tel = u.telescope.grant(f"{self.name}/park-check")
            try:
                at_park = bool(await tel.get("AtPark"))
            except DeviceError as exc:
                log.info("%s: %s: AtPark while waiting for a lease: %s", self.name, u.name, exc)
                continue  # unreadable: the supervisor says so; asked again next time
            finally:
                tel.revoke("park check done")
            if at_park:
                continue
            tried.add(u.name)
            log.warning(
                "%s: %s is not parked: parking it so a lease can be granted", self.name, u.name
            )
            parked, _, error = await self._park_outside(u, f"park-while-waiting:{u.name}")
            if error is not None:
                log.error("%s: %s: park while waiting for a lease: %s", self.name, u.name, error)
            self._event(
                "park_while_waiting",
                telescope=u.name,
                parked=parked,
                error=error,
                level="warning" if error is None else "error",
            )
            if not parked and await self._recover_unparked(u, error or "the park did not end"):
                tried.discard(u.name)  # still not parked: again at the next recheck

    async def _recover_unparked(self, unit: TelescopeUnit, error: str) -> bool:
        """A telescope that cannot be parked while a lease request waits
        (module doc, "The closed phase"): the supervisor grants no lease
        until it is, and a generation (where the ladder otherwise runs)
        needs a lease. So its telescope recovery ladder runs here, with
        grants of its own and the enclosure closed -- the same rungs and
        guards as in a generation -- then it is parked again
        (n20261215: T4's PWI2 lost the mount, the park failed once, and the
        enclosure waited ~10 h for a lease that could never come).

        True: the ladder ran and it is still not parked (try again at the
        next recheck: the ladder climbs, and is exhausted in the end).
        False: parked, no ladder, or exhausted (escalated: an agent at work,
        or the telescope gives up for the night)."""
        ladder = unit.recovery
        if ladder is None or "telescope" not in ladder.policies:
            return False
        holder = f"{self.name}/unparked-recovery:{unit.name}"
        tel, cam = unit.telescope.grant(holder), unit.camera.grant(holder)
        self._event(
            "recovery_start",
            gen=None,
            telescope=unit.name,
            device="telescope",
            why=f"not parked while waiting for a lease: {error[:200]}",
        )

        async def others(device: str, member: str) -> Any:
            return await cam.get(member) if device == "camera" else None

        try:
            result = await ladder.recover(
                "telescope",
                reconnect=lambda: unit.telescope.reconnect("recovery"),
                probe=lambda member: tel.get(member),
                others=others,
                call=lambda member, *args: tel.call(member, *args),
                again=True,
            )
        except GrantRevoked:
            return False
        finally:
            tel.revoke("unparked recovery done")
            cam.revoke("unparked recovery done")
        self._event(
            "recovery_done",
            gen=None,
            telescope=unit.name,
            device="telescope",
            recovered=result.recovered,
            tried=[f"{r}: {o}" for r, o in result.tried],
        )
        if result.recovered:
            parked, _, perr = await self._park_outside(unit, f"park-after-recovery:{unit.name}")
            if perr is not None:
                log.error("%s: %s: park after its recovery: %s", self.name, unit.name, perr)
            self._event(
                "park_while_waiting",
                telescope=unit.name,
                parked=parked,
                error=perr,
                after="recovery",
                level="info" if parked else "error",
            )
            return not parked
        if unit.sitting_out is not None:
            return False  # escalated already: it sits out on
        why = self._escalate(unit, "telescope", error, result.tried)
        if why is None:
            return False  # an agent is at work: out of the plan meanwhile
        self._sit_out(
            unit,
            f"recovery ladder exhausted (telescope, not parked while waiting for a lease); {why}",
            "telescope",
            readmit_required=False,
        )
        return False

    async def _operator_park(self, state: _Generation, unit: TelescopeUnit, tel: Grant) -> None:
        """Park this one telescope now (:meth:`request_park`): its guider is
        stopped and any slew aborted first. The roof is not touched."""
        why, unit.park_requested = unit.park_requested, None
        report = CleanupReport(state.gen, [unit.name])
        await self._stop_guider(unit.name, report)
        await self._abort_slew(unit.name, tel, report)
        await self._park(unit.name, tel, report)
        self._event(
            "operator_parked",
            gen=state.gen,
            telescope=unit.name,
            parked=unit.name in report.parked,
            errors=report.errors,
            reason=why,
            level="warning" if report.errors else "info",
        )

    def _idle_release_due(self, state: _Generation, me: TelescopeUnit) -> bool:
        """Every working telescope has been idle for ``idle_release_after``:
        ``me`` (just back from its wait) and every other one (waiting now)."""
        after = self.config.idle_release_after
        if after is None or state.closed:
            return False
        now = time.monotonic()
        for name in state.working:
            u = self.units[name]
            if u is not me and not u.idle:
                return False
            if u.idle_since is None or now - u.idle_since < after:
                return False
        return True

    async def _observe_preemptible(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
    ) -> None:
        """:meth:`_observe` as a child task that :meth:`preempt` can stop
        (module doc). Raises what the observation raised, or
        :class:`Preempted`."""
        task = asyncio.create_task(
            self._observe(state, unit, tel, cam, obs, taken),
            name=f"{self.name}-{unit.name}-obs-{state.gen}",
        )
        try:
            while True:
                wake = asyncio.ensure_future(unit.wake.wait())
                try:
                    await asyncio.wait({task, wake}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    wake.cancel()
                if task.done():
                    return task.result()
                unit.wake.clear()
                policy = unit.preempt_policy
                if policy == "now" or (policy == "now-after-readout" and not unit.exposing):
                    await self._stop_observation(state, unit, tel, cam, task, policy)
                # Otherwise: "next" needs nothing here, and _observe stops
                # itself at the readout boundary.
        finally:
            if not task.done() and task not in self._orphans:
                task.cancel()
                await asyncio.wait({task})
            if task.done() and not task.cancelled():
                task.exception()  # retrieved: the caller already has its outcome
            unit.guide_params = unit.guide_restarted_at = None
            unit.guide_restart_fails = 0
            if obs.guide and unit.guider is not None:
                await unit.guider.stop("observation ended")  # bounded, never raises
                self._event("guiding_stopped", gen=state.gen, telescope=unit.name)
            if obs.follow is not None:
                await self._follow_end(state, unit, tel)

    async def _stop_observation(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        task: asyncio.Task,
        policy: str,
    ) -> None:
        """Cancel the observation task (bounded) and make the camera and the
        mount ready for the next target: abort the exposure and any slew, no
        park. Raises :class:`Preempted` (or returns, if the task finished on
        its own meanwhile: the caller then takes its result)."""
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=self.config.cancel_ack_timeout)
        if not done:
            for g in (tel, cam):
                g.revoke("preempted observation ignored cancellation")
            self._orphans.add(task)
            task.add_done_callback(self._orphan_done)
            self._event(
                "preempt_not_acknowledged", gen=state.gen, telescope=unit.name, level="critical"
            )
            log.critical("%s: %s: preempted observation ignored cancellation", self.name, unit.name)
            raise _PreemptStuck(f"{unit.name}: preempted observation ignored cancellation")
        if not task.cancelled():
            return  # it finished (or failed) by itself first
        unit.exposing = False
        report = CleanupReport(state.gen, [unit.name])
        aborts = [
            self._cleanup_camera(unit.name, cam, report),
            self._abort_slew(unit.name, tel, report),
        ]
        if self._spec_job is not None and self._spec_job_owner == unit.name:
            aborts.append(self._abort_spectrograph(f"{unit.name} preempted ({policy})", report))
        await asyncio.gather(*aborts)
        self._record_preemption(state, unit, policy, bool(report.aborted), report.errors)
        if report.errors:
            # The camera or mount did not take the abort: an ordinary error
            # of this telescope (abort, park, back off).
            raise _PreemptAbortFailed("; ".join(report.errors))
        raise Preempted(policy)

    def _orphan_done(self, task: asyncio.Task) -> None:
        self._orphans.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.warning("%s: orphaned observation ended: %r", self.name, task.exception())

    def _record_preemption(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        policy: str,
        aborted: bool,
        errors: list[str] | None = None,
    ) -> None:
        latency = time.monotonic() - unit.preempt_t
        self.preemptions.append(
            {
                "gen": state.gen,
                "telescope": unit.name,
                "policy": policy,
                "reason": unit.preempt_reason,
                "aborted": aborted,
                "latency": latency,
            }
        )
        self._event(
            "preempted",
            gen=state.gen,
            telescope=unit.name,
            policy=policy,
            aborted=aborted,
            errors=errors or [],
            latency=latency,
        )

    def _report(self, unit: TelescopeUnit, obs: Observation, outcome: str, taken: list) -> None:
        if unit.attempt is not None and unit.attempt[0] == obs.name:
            unit.attempt = None
            self._note_attempt(unit, obs, outcome, len(taken))
        files = [
            f.path
            for f in taken
            if isinstance(f, PendingFrame | SpectrumFrame) and f.path is not None
        ]
        try:
            if self._report_files and (self.imaging is not None or self.spectra is not None):
                self.plan.report(unit.name, obs, outcome, len(taken), files=files)
            else:
                self.plan.report(unit.name, obs, outcome, len(taken))
        except Exception:  # the plan's bug must not end this telescope's night
            log.exception("%s: plan.report(%s, %s)", self.name, unit.name, obs.name)
        self._observation_boundary(unit)

    # -- sitting out (module doc) ---------------------------------------------------------

    def _observation_boundary(self, unit: TelescopeUnit) -> None:
        """``unit`` ended an observation: every telescope sitting out (not
        waiting for a readmit or an agent) is checked again before the next
        one, at most every ``sit_out_min_gap`` s (module doc, "Sitting out")."""
        now = time.monotonic()
        for u in self.units.values():
            if (
                u is unit
                or u.sitting_out is None
                or u.readmit_required
                or u.escalation is not None
                or not u.active
            ):
                continue
            due = max(now, u.sit_out_checked_at + self.config.sit_out_min_gap)
            if due < u.retry_at:
                u.retry_at = due
                u.rejoin.set()

    def _sit_out_due(self, unit: TelescopeUnit, now: float | None = None) -> bool:
        return (
            unit.active
            and unit.sitting_out is not None
            and unit.escalation is None
            and unit.retry_at <= (time.monotonic() if now is None else now)
        )

    async def _sit_out_check(self, unit: TelescopeUnit, state: _Generation | None = None) -> bool:
        """Check a telescope sitting out (module doc, "Sitting out"): the
        plan first (nothing more tonight: it is finished), then -- unless
        only a readmit lets it back -- its device's recovery-ladder verify
        (robofast's own check, as after an agent's retry); failing that, at
        most every ``sit_out_recheck`` s, its ladder again (within its
        guards). True: it rejoined."""
        cfg = self.config
        now = time.monotonic()
        unit.sit_out_checked_at = now
        unit.retry_at = now + cfg.sit_out_recheck
        if unit.sitting_out is None:
            return True
        answer = await self._peek(unit)
        if answer is None or not unit.active:
            return False  # nothing more for it tonight (or a plan error)
        unit.sit_out_dark_only = isinstance(answer, Observation) and not answer.light
        if unit.readmit_required or unit.sitting_out is None:
            return unit.sitting_out is None
        kind = unit.sit_out_device or "telescope"
        gen = state.gen if state is not None else None
        try:
            await self._verify_device(unit, kind)
        except Exception as exc:
            error = str(exc)[:200] or repr(exc)
        else:
            self._event("sit_out_check", gen=gen, telescope=unit.name, device=kind, ok=True)
            self._rejoin(unit, f"the {kind} passed robofast's check")
            return True
        ladder = unit.recovery
        climb = ladder is not None and kind in ladder.policies and now >= unit.sit_out_climb_at
        self._event(
            "sit_out_check",
            gen=gen,
            telescope=unit.name,
            device=kind,
            ok=False,
            error=error,
            climb=climb,
        )
        if not climb:
            return False
        unit.sit_out_climb_at = now + cfg.sit_out_recheck
        result = await self._sit_out_climb(unit, kind, state)
        unit.retry_at = time.monotonic() + cfg.sit_out_recheck
        if result is not None and result.recovered:
            self._rejoin(unit, f"the {kind} recovered by {result.tried[-1][0]}")
            return True
        return False

    async def _sit_out_climb(
        self, unit: TelescopeUnit, kind: str, state: _Generation | None
    ) -> RecoveryResult | None:
        """``kind``'s ladder for a telescope sitting out, with grants of its
        own (fenced with the generation's, inside one), as in a generation."""
        holder = f"{self.name}/sit-out:{unit.name}"
        scratch = _Generation(state.gen if state is not None else 0, None, set())
        for owner, held in (
            (unit.focuser, scratch.focusers),
            (unit.rotator, scratch.rotators),
            (unit.filterwheel, scratch.filterwheels),
            (unit.calstage, scratch.calstages),
        ):
            if owner is not None:
                held[unit.name] = owner.grant(holder)
        tel, cam = unit.telescope.grant(holder), unit.camera.grant(holder)
        mine = [
            tel,
            cam,
            *scratch.focusers.values(),
            *scratch.rotators.values(),
            *scratch.filterwheels.values(),
            *scratch.calstages.values(),
        ]
        if state is not None:
            state.extra_grants.extend(mine)
        try:
            return await self._recover_device(
                scratch, unit, tel, cam, unit.sitting_out or "", kind=kind, again=True
            )
        except Exception as exc:  # a check must never end the sequencer
            log.exception("%s: %s: the %s ladder while sitting out", self.name, unit.name, kind)
            self._event("sit_out_climb_failed", telescope=unit.name, device=kind, error=repr(exc))
            return None
        finally:
            for g in mine:
                g.revoke("sit-out check done")

    def readmit(self, telescope: str, operator: str, reason: str) -> bool:
        """An operator lets ``telescope`` back in (module doc, "Sitting
        out"): it is checked at once (robofast's own check, then its ladder)
        and rejoins when the check passes. Also clears a telescope that gave
        up for the night (frames that could not be written ...: the
        operator says it is fixed). Returns whether it was out."""
        unit = self.units.get(telescope)
        if unit is None:
            raise ValueError(f"readmit({telescope!r})")
        was = unit.sitting_out is not None or unit.gave_up
        self._event(
            "readmit",
            telescope=telescope,
            operator=operator,
            reason=reason,
            was_out=was,
            level="warning",
        )
        log.warning("%s: readmit by %s: %s (was out: %s)", telescope, operator, reason, was)
        if unit.gave_up:
            unit.gave_up = False
            unit.restored.pop("gave_up", None)
            if unit.sitting_out is None:
                self._rejoin(unit, f"readmitted by {operator}", let_in=True)
                return True
        if unit.sitting_out is not None:
            unit.readmit_required = False
            unit.no_errors()  # let back in: its errors in a row start again
            unit.sit_out_climb_at = 0.0
            unit.sit_out_checked_at = 0.0
            unit.retry_at = time.monotonic()
            self._night_changed(unit)
            unit.rejoin.set()
        return was

    async def _wait_out_backoff(self, state: _Generation, unit: TelescopeUnit) -> bool:
        """Wait out ``unit``'s error backoff, unless every other telescope
        stops working first (then return False: the generation is over, and
        the enclosure should close while this one waits). A telescope
        sitting out waits too, but holds nobody's enclosure open, and is
        checked whenever it is due (module doc, "Sitting out")."""
        if not unit.active:
            return False
        delay = unit.retry_at - time.monotonic()
        if delay <= 0 and unit.sitting_out is None:
            return True
        if self.config.backoff_keeps_open and not state.closed and unit.sitting_out is None:
            state.waiting.add(unit.name)  # before leaving: the generation goes on
        state.leave_working(unit.name)
        while True:
            if state.idle.is_set():
                state.waiting.discard(unit.name)
                if unit.usable:
                    state.backing_off.add(unit.name)
                return False
            if self._sit_out_due(unit) and not state.revoked:
                try:
                    back = await self._sit_out_check(unit, state)
                except GrantRevoked:
                    back = False
                if back and not state.idle.is_set():
                    state.waiting.discard(unit.name)
                    state.working.add(unit.name)
                    return True
                if not unit.active:
                    state.leave(unit.name)
                    return False
                continue
            # An escalation ending (robofast/escalation.py), or a telescope
            # sitting out falling due, wakes it early.
            await _wait_any([state.idle, unit.rejoin], max(0.0, unit.retry_at - time.monotonic()))
            if state.idle.is_set():
                continue
            unit.rejoin.clear()
            if not unit.active:
                state.leave(unit.name)
                return False
            if unit.sitting_out is not None:
                # Sitting out (an agent's end, say): it holds nothing open.
                if unit.name in state.waiting:
                    state.leave(unit.name)
                continue
            delay = unit.retry_at - time.monotonic()
            if delay <= 0:
                state.waiting.discard(unit.name)
                state.working.add(unit.name)
                return True

    async def _telescope_failed(
        self, state: _Generation, unit: TelescopeUnit, tel: Grant, cam: Grant, error: str
    ) -> None:
        cfg = self.config
        unit.consecutive_errors += 1
        state.errors += 1
        self._event(
            "telescope_error",
            gen=state.gen,
            telescope=unit.name,
            error=error,
            errors=unit.consecutive_errors,
        )
        log.error("%s: %s: %s", self.name, unit.name, error)
        # Make this telescope safe now, with this generation's grants (so the
        # fence still covers it); the generation's cleanup repeats it.
        report = CleanupReport(state.gen, [unit.name])
        if self._spec_job is not None and self._spec_job_owner == unit.name:
            await self._abort_spectrograph(f"{unit.name}: {error}", report)
        try:
            await self._cleanup_unit(unit.name, tel, cam, report)
        except GrantRevoked:
            return  # fenced: the generation is ending and its cleanup takes over
        self._event(
            "telescope_safed",
            gen=state.gen,
            telescope=unit.name,
            aborted=bool(report.aborted),
            parked=bool(report.parked),
            errors=report.errors,
        )
        if is_cooling_fault(error):
            await self._camera_cooling_failed(state, unit, tel, cam, error)
            return
        result = await self._recover_device(state, unit, tel, cam, error)
        # The same error in a row is counted, and the third time it escalates
        # (JDE 2026-12-18) -- unless the ladder brought the device back: that
        # is only provisional, and a fault that comes back before the device
        # proves itself climbs on to the next rung and escalates when none is
        # left (robofast/recovery.py; JDE 2026-12-26: T4 n20261224/25, the
        # third repeat escalated before the restart rung ran). The guider's
        # ladder keeps its own time rule (clouds; fault nights, I16).
        same = self._count_error(unit, error)
        if result is not None and result.recovered:
            same = unit.same_errors = min(same, cfg.max_consecutive_errors - 1)
        repeat = same >= cfg.max_consecutive_errors
        if result is not None and result.exhausted:
            # The ladder's last step: escalate; the telescope sits out (module
            # doc, "Sitting out"). Failed again before proving itself after
            # every rung: it answers but does not work, so its own check
            # would let it straight back in: as a repeat, only a retry or a
            # readmit does.
            repeat = repeat or result.unproven
            how = "failed again before proving itself" if result.unproven else "exhausted"
            why = self._escalate(unit, result.device, error, result.tried, repeat=repeat)
            if why is None:
                return  # an agent is at work: the telescope is out of the plan meanwhile
            self._sit_out(
                unit,
                f"recovery ladder {how} ({result.device}); {why}",
                result.device,
                readmit_required=repeat,
            )
            return
        if repeat:
            kind = result.device if result is not None else "telescope"
            self._repeated_error(unit, kind, error, result.tried if result is not None else [])
        else:
            unit.retry_at = time.monotonic() + cfg.error_backoff
            self._event("telescope_backoff", telescope=unit.name, seconds=cfg.error_backoff)

    def _count_error(self, unit: TelescopeUnit, error: str) -> int:
        """Count ``error`` towards ``unit``'s errors of the same kind in a row
        (module doc, "Sitting out"); returns that count."""
        # The same kind: the same device and error, whatever the member it
        # came from ("t1.camera.ImageReady: ..." and "t1.camera.StartExposure:
        # ..." are one dead camera) and whatever its numbers.
        sig = fault_signature("", _MEMBER.sub(r"\1:", error))
        if sig == unit.error_signature:
            unit.same_errors += 1
        else:
            unit.error_signature, unit.same_errors = sig, 1
        return unit.same_errors

    def _repeated_error(
        self, unit: TelescopeUnit, kind: str, error: str, tried: list[tuple[str, str]]
    ) -> None:
        """The same error ``max_consecutive_errors`` times in a row (JDE
        2026-12-18): escalate (an agent, if configured, and a person), and
        sit out until let back in: the agent's retry, verified, or an
        operator's ``readmit`` (module doc, "Sitting out")."""
        why = self._escalate(unit, kind, error, tried, repeat=True)
        if why is None:
            return  # an agent is at work; its end decides
        self._sit_out(
            unit,
            f"the same error {unit.same_errors} times in a row ({_fault_text(error)}); {why}",
            kind,
            readmit_required=True,
        )

    def _sit_out(
        self, unit: TelescopeUnit, why: str, device: str | None, *, readmit_required: bool
    ) -> None:
        """``unit`` sits out (module doc, "Sitting out"): out of the plan,
        holding nobody's enclosure open, checked again at the next
        observation boundary (unless ``readmit_required``)."""
        cfg = self.config
        now = time.monotonic()
        unit.sitting_out = why[:500] or "sitting out"
        unit.sit_out_device = device
        unit.readmit_required = unit.readmit_required or readmit_required
        unit.sit_out_checked_at = now
        unit.sit_out_climb_at = now + cfg.sit_out_recheck
        unit.retry_at = now + cfg.sit_out_recheck
        self._event(
            "sitting_out",
            telescope=unit.name,
            errors=unit.consecutive_errors,
            device=device,
            reason=unit.sitting_out,
            readmit_required=unit.readmit_required,
            level="critical",
        )
        until = (
            "until let back in (the agent's retry or an operator's readmit)"
            if unit.readmit_required
            else "checked again at the next observation, and rejoins when the check passes"
        )
        self.alarm(unit.name, f"{unit.name} sitting out, {until}: {why[:300]}")
        self._night_changed(unit)
        unit.rejoin.set()  # wake the waits: it no longer holds a generation open

    def _rejoin(self, unit: TelescopeUnit, how: str, *, let_in: bool = False) -> None:
        """``unit`` is back in (module doc, "Sitting out"). ``let_in``: by
        the agent's retry or an operator (its errors in a row start again);
        else its own check passed, and the same error again still counts
        towards ``max_consecutive_errors`` until an observation ends well."""
        why = unit.sitting_out
        unit.sitting_out = unit.sit_out_device = None
        unit.readmit_required = False
        unit.restored.pop("sitting_out", None)  # sitting out again is this run's
        if let_in:
            unit.no_errors()
        unit.retry_at = time.monotonic()
        # Its ladder is not reset: back in is not proven (robofast/recovery.py);
        # failing again before a science step escalates again.
        self._event("rejoined", telescope=unit.name, how=how, was=why, level="warning")
        log.warning("%s: %s rejoins (%s); it sat out: %s", self.name, unit.name, how, why)
        self._night_changed(unit)
        unit.rejoin.set()

    # -- a camera that cannot reach its setpoint (module doc) ---------------------------

    async def _camera_cooling_failed(
        self, state: _Generation, unit: TelescopeUnit, tel: Grant, cam: Grant, error: str
    ) -> None:
        """A :class:`~robofast.cooling.CoolingFault` (the telescope is safe
        already): climb the camera's ladder, if it has one; recovered, the
        telescope goes on (after the usual backoff); exhausted (and
        escalated) or no ladder, the camera is disabled for the night and
        the telescope goes on without it (spectra)."""
        cfg = self.config
        ladder = unit.recovery
        if ladder is None or "camera" not in ladder.policies:
            skipped = None if ladder is None else ladder.skipped.get("camera")
            why = (
                "no camera recovery ladder configured"
                if skipped is None
                else f"camera recovery ladder skipped in the config ({skipped})"
            )
            self._disable_camera(unit, f"{_fault_text(error)}; {why}")
            return
        result = await self._recover_device(state, unit, tel, cam, error, kind="camera")
        # None: fenced mid-ladder (the generation is ending); counted as any
        # error, and the next light frame finds the CCD warm again.
        same = self._count_error(unit, error)
        if result is not None and result.exhausted:
            why = self._escalate(unit, "camera", error, result.tried)
            if why is None:
                return  # an agent is at work; its end disables the camera or not
            self._disable_camera(
                unit, f"{_fault_text(error)}; recovery ladder exhausted ({_tried(result)}); {why}"
            )
            return
        if same >= cfg.max_consecutive_errors:
            self._repeated_error(unit, "camera", error, result.tried if result is not None else [])
        else:
            unit.retry_at = time.monotonic() + cfg.error_backoff
            self._event("telescope_backoff", telescope=unit.name, seconds=cfg.error_backoff)

    def _disable_camera(self, unit: TelescopeUnit, why: str) -> None:
        """No more exposures on ``unit``'s camera tonight (module doc); the
        telescope goes on with what needs no camera (spectra), at once."""
        if unit.camera_disabled is not None:
            return
        unit.camera_disabled = why
        unit.no_errors()  # handled: it does not count towards sitting out
        unit.retry_at = time.monotonic()
        self._event("camera_disabled", telescope=unit.name, reason=why[:500], level="critical")
        self.alarm(
            unit.name,
            f"{unit.name} camera DISABLED for the night (no imaging; spectra go on): {why[:300]}",
        )
        self._tell_plan_camera(unit, False, why)

    # -- the night's decisions, across its runs (module doc) -------------------------

    def _restore_night(self) -> None:
        """Apply what earlier runs of tonight decided (module doc, "The
        night's decisions"), before anything touches a device."""
        ns = self.night_state
        if ns is None:
            return
        ns.load()
        self._event(
            "night_state",
            night=ns.night,
            loaded=ns.loaded,
            path=str(ns.path),
            level="warning" if ns.loaded.startswith("unreadable") else "info",
        )
        now = self.clock()
        if ns.spectrograph_restarts:
            # As the ladders' power cycles: by age, on this run's clock.
            self.spectrograph_restarts = sorted(
                time.monotonic() - (now - w).total_seconds() for w in ns.spectrograph_restarts
            )
            self._event(
                "spectrograph_restarts_restored",
                restarts=len(ns.spectrograph_restarts),
                night=ns.night,
            )
        for name, t in ns.telescopes.items():
            unit = self.units.get(name)
            if unit is None or t.empty():
                continue
            unit.incidents_before = t.incidents
            for kind, n in t.agent_runs.items():
                self._agent_runs[(name, kind)] = n
            for sig, when in t.faults_escalated.items():
                self._faults_escalated[(name, sig)] = when
            if unit.recovery is not None:
                for kind, times in t.powercycles.items():
                    unit.recovery.restore_cycles(kind, [(now - w).total_seconds() for w in times])
                for kind, n in t.failed_powercycles.items():
                    unit.recovery.restore_failed_cycles(kind, n)
            if t.camera_disabled is not None:
                unit.camera_disabled = unit.restored["camera_disabled"] = t.camera_disabled
                self._tell_plan_camera(unit, False, t.camera_disabled)
            if t.gave_up is not None:
                unit.gave_up = True
                unit.restored["gave_up"] = t.gave_up
            if t.sitting_out is not None:
                # Still sitting out: checked at once (a new run is an
                # observation boundary), unless only a readmit lets it back.
                unit.sitting_out = unit.restored["sitting_out"] = t.sitting_out
                unit.sit_out_device = t.sit_out_device
                unit.readmit_required = t.readmit_required
                unit.retry_at = (
                    time.monotonic() + self.config.sit_out_recheck if t.readmit_required else 0.0
                )
            self._event(
                "night_state_restored",
                telescope=name,
                night=ns.night,
                gave_up=t.gave_up,
                sitting_out=t.sitting_out,
                readmit_required=t.readmit_required,
                camera_disabled=t.camera_disabled,
                powercycles={k: len(v) for k, v in t.powercycles.items()},
                incidents=t.incidents,
                level="warning" if t.gave_up or t.camera_disabled else "info",
            )
            log.warning(
                "%s: %s: tonight (%s) so far: gave up %s, camera disabled %s, power cycles %s",
                self.name,
                name,
                ns.night,
                t.gave_up,
                t.camera_disabled,
                {k: len(v) for k, v in t.powercycles.items()},
            )

    def _night_changed(self, unit: TelescopeUnit, why: str = "") -> None:
        """A decision for the night on ``unit``: keep it (module doc)."""
        ns = self.night_state
        if ns is None:
            return
        t = ns.telescope(unit.name)
        if not unit.gave_up:
            t.gave_up = None  # an operator's readmit
        elif t.gave_up is None:
            t.gave_up = why[:500] or "gave up"
        t.sitting_out = unit.sitting_out
        t.sit_out_device = unit.sit_out_device
        t.readmit_required = unit.readmit_required
        if unit.camera_disabled is not None:
            t.camera_disabled = unit.camera_disabled[:500]
        t.incidents = max(t.incidents, unit.incidents_before + len(unit.incidents))
        t.agent_runs = {k: n for (tel, k), n in self._agent_runs.items() if tel == unit.name}
        t.faults_escalated = {
            sig: when for (tel, sig), when in self._faults_escalated.items() if tel == unit.name
        }
        ns.save()

    def _night_cycle(self, unit: TelescopeUnit, kind: str) -> None:
        """The recovery ladder counted a power cycle of ``unit``'s ``kind``."""
        ns = self.night_state
        if ns is None:
            return
        ns.telescope(unit.name).powercycles.setdefault(kind, []).append(self.clock())
        ns.save()

    def _night_failed_cycles(self, unit: TelescopeUnit, kind: str, n: int) -> None:
        """The recovery ladder's count of ``unit``'s ``kind`` power cycles in
        a row that did not bring it back changed."""
        ns = self.night_state
        if ns is None:
            return
        failed = ns.telescope(unit.name).failed_powercycles
        if n:
            failed[kind] = n
        else:
            failed.pop(kind, None)
        ns.save()

    def _night_spectrograph(self) -> None:
        """A spectrograph restart was counted (module doc)."""
        ns = self.night_state
        if ns is None:
            return
        ns.spectrograph_restarts.append(self.clock())
        ns.save()

    def _tell_plan_camera(self, unit: TelescopeUnit, available: bool, why: str) -> None:
        hook = getattr(self.plan, "set_camera_available", None)
        if hook is None:
            return
        try:
            hook(unit.name, available, why)
        except Exception:  # the plan's bug must not end this telescope's night
            log.exception("%s: plan.set_camera_available(%s)", self.name, unit.name)

    @staticmethod
    def _camera_usable(unit: TelescopeUnit) -> None:
        """Raise :class:`Unsupported` once ``unit``'s camera is disabled."""
        if unit.camera_disabled is not None:
            raise Unsupported(f"{unit.name}'s camera is disabled tonight: {unit.camera_disabled}")

    async def _cooling_settle(self, unit: TelescopeUnit, grant: Grant, why: str) -> None:
        """The recovery check for a cooling fault: the cooler set again and
        the CCD back at its setpoint (:meth:`CameraCooling.settle`)."""
        assert unit.cooling is not None
        await unit.cooling.settle(grant, why)

    def _devices(
        self, state: _Generation, unit: TelescopeUnit, tel: Grant, cam: Grant
    ) -> dict[str, tuple[DeviceOwner, Grant]]:
        out = {"telescope": (unit.telescope, tel), "camera": (unit.camera, cam)}
        for kind, owner, grants in (
            ("focuser", unit.focuser, state.focusers),
            ("rotator", unit.rotator, state.rotators),
            ("filterwheel", unit.filterwheel, state.filterwheels),
            ("calstage", unit.calstage, state.calstages),
        ):
            if owner is not None and unit.name in grants:
                out[kind] = (owner, grants[unit.name])
        return out

    async def _recover_device(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        error: str,
        *,
        kind: str | None = None,
        again: bool = False,
    ) -> RecoveryResult | None:
        """Climb the failed device's recovery ladder, if it has one
        (docs/recovery.md); ``kind``: that device's (else from ``error``);
        ``again``: a recheck of a device already escalated (the ladder's).
        A cooling fault's rungs must also bring the CCD back to its
        setpoint (module doc)."""
        ladder = unit.recovery
        if ladder is None:
            return None
        devices = self._devices(state, unit, tel, cam)
        if kind is None:
            kind = ladder.device_for(error, {k: o.name for k, (o, _) in devices.items()})
        if kind is None and ACQUISITIONS_FAILED in error and "guider" in ladder.policies:
            # The guider found nothing on target after target: its camera
            # may be what is wrong (night 2026-12-17: T2's guide camera kept
            # a 192 px window for 4.6 h); its ladder reconnects it, and the
            # reopened camera has its window set again.
            kind = "guider"
        if kind is None or (kind == "guider" and unit.guider is None):
            return None
        self._event("recovery_start", gen=state.gen, telescope=unit.name, device=kind)

        async def others(device: str, member: str) -> Any:
            if device not in devices:
                return None
            return await devices[device][1].get(member)

        tel_owner = unit.telescope
        mount = MountAccess(
            reconnect=lambda: tel_owner.reconnect("recovery"),
            probe=lambda member: tel.get(member),
            call=lambda member, *args: tel.call(member, *args),
        )
        call: Callable[..., Awaitable[Any]] | None = None
        if kind == "guider":
            reconnect, probe = self._guider_access(unit)
        else:
            owner, grant = devices[kind]
            reconnect = lambda: owner.reconnect("recovery")  # noqa: E731
            probe = lambda member: grant.get(member)  # noqa: E731
            call = lambda member, *args: grant.call(member, *args)  # noqa: E731
        check = None
        check_time = 0.0
        if kind == "camera" and unit.cooling is not None and is_cooling_fault(error):
            check = lambda: self._cooling_settle(unit, cam, "recovery")  # noqa: E731
            check_time = unit.cooling.config.recovery_settle + 30.0
        try:
            result = await ladder.recover(
                kind,
                reconnect=reconnect,
                probe=probe,
                others=others,
                call=call,
                mount=None if kind == "telescope" else mount,
                check=check,
                check_time=check_time,
                again=again,
            )
        except GrantRevoked:
            return None  # fenced: the generation's cleanup takes over
        self._event(
            "recovery_done",
            gen=state.gen,
            telescope=unit.name,
            device=kind,
            recovered=result.recovered,
            tried=[f"{r}: {o}" for r, o in result.tried],
        )
        return result

    @staticmethod
    def _guider_access(unit: TelescopeUnit) -> tuple[Callable, Callable]:
        """The recovery ladder's view of a telescope's guider (docs/recovery.md):
        its ``reconnect`` (the service closes and opens its camera again)
        and its ``status``."""
        guider = unit.guider

        async def reconnect() -> None:
            fn = getattr(guider, "reconnect", None)
            if fn is None:
                raise RuntimeError(f"{unit.name}'s guider cannot reconnect its camera")
            await fn()

        async def probe(member: str) -> Any:
            fn = getattr(guider, member, None)
            return {} if fn is None else await fn()

        return reconnect, probe

    # -- escalation: the ladder's last step (robofast/escalation.py) ------------------------

    def _escalate(
        self,
        unit: TelescopeUnit,
        kind: str,
        error: str,
        tried: list[tuple[str, str]],
        *,
        repeat: bool = False,
    ) -> str | None:
        """``kind``'s ladder is exhausted, or (``repeat``) the same error came
        ``max_consecutive_errors`` times in a row: open an incident. Start
        its agent in the background (None: the telescope is out of the plan
        until the agent ends) or, with no agent to run, end the incident at
        once and return why (the telescope sits out: module doc, "Sitting
        out")."""
        ladder = unit.recovery
        pol = ladder.escalation(kind) if ladder is not None and kind in ladder.policies else None
        number = unit.incidents_before + len(unit.incidents) + 1
        inc = Incident(unit.name, kind, number, error, list(tried), repeat=repeat)
        unit.incidents.append(inc)
        key = (unit.name, kind)
        sig = (unit.name, fault_signature(kind, error))
        runs = self._agent_runs.get(key, 0)
        if pol is None:
            inc.agent = f"no agent (no recovery ladder for the {kind})"
        elif pol.skipped:
            inc.agent = "skipped by the config (escalate.agent: false)"
        elif pol.agent is None:
            inc.agent = "no agent configured"
        elif runs >= pol.max_per_night:
            inc.agent = (
                f"not run: the {kind} was escalated {runs} time(s) tonight "
                f"(max_per_night {pol.max_per_night})"
            )
        elif sig in self._faults_escalated:
            inc.agent = (
                f"not run: the same fault was escalated at {self._faults_escalated[sig]} "
                "and came back"
            )
        else:
            self._agent_runs[key] = runs + 1
            self._faults_escalated[sig] = inc.started
            self._night_changed(unit)
            inc.agent = "running"
            unit.escalation = inc
            # Out of the plan until the agent ends (it wakes the waits sooner).
            assert ladder is not None
            unit.retry_at = (
                time.monotonic() + pol.timeout + ladder.policies[kind].verify_timeout + 60
            )
            self._event(
                "escalation_start",
                telescope=unit.name,
                device=kind,
                incident=inc.id,
                timeout=pol.timeout,
            )
            context = self._escalation_context(unit, inc, pol)
            task = asyncio.get_running_loop().create_task(
                self._run_escalation(unit, inc, pol, context),
                name=f"{self.name}-escalation-{inc.id}",
            )
            self._escalations.add(task)
            task.add_done_callback(self._escalations.discard)
            return None
        inc.finish(
            "dropped",
            "the same error came again and again" if repeat else "the recovery ladder is exhausted",
        )
        self._incident_done(unit, inc)
        return f"escalation: {inc.agent}"

    async def _stop_escalations(self) -> None:
        """The sequencer is stopping: kill every agent at work, and end its
        incident (dropped; the person is told)."""
        if self._escalations:
            await stop_tasks(list(self._escalations), self.config.cancel_ack_timeout + 20)
        for u in self.units.values():
            if u.escalation is not None:  # cancelled before it started
                u.escalation.agent = "interrupted: the sequencer stopped"
                self._end_escalation(u, u.escalation, "the sequencer stopped")

    def _escalation_context(self, unit: TelescopeUnit, inc: Incident, pol: Any) -> dict[str, Any]:
        """What the agent is given (docs/recovery.md, "The agent hook")."""
        name = unit.name
        entries = [
            e
            for e in self.timeline.recent(max(1000, pol.log_entries * 5), skip_sent=True)
            if str(e.get("source", "")).startswith(f"{name}.")
            or (e.get("detail") or {}).get("telescope") == name
        ][-pol.log_entries :]
        try:
            from robofast.sequencer_service import snapshot

            status = snapshot(self)
            status.pop("timeline", None)
        except Exception as exc:  # the context must not fail for want of a status
            status = {"error": repr(exc)}
        owner = self._owner(unit, inc.device)
        return {
            "schema": 1,
            "incident": inc.id,
            "time": inc.started,
            "sequencer": self.name,
            "telescope": name,
            "device": inc.device,
            "device_name": owner.name if owner is not None else None,
            "error": inc.error,
            "tried": [{"rung": r, "outcome": o} for r, o in inc.tried],
            "other_telescopes": sorted(n for n in self.units if n != name),
            "timeout": pol.timeout,
            "safe": [*DEFAULT_SAFE, *pol.safe],
            "contract": (
                "Exit 0 if the device should be retried (robofast verifies it "
                "itself), nonzero otherwise. Write a summary for a person -- "
                "diagnosis, what you did, the result -- to the file "
                "$ROBOFAST_ESCALATION_SUMMARY (or stdout)."
            ),
            "timeline": entries,
            "status": status,
        }

    async def _run_escalation(
        self, unit: TelescopeUnit, inc: Incident, pol: Any, context: dict[str, Any]
    ) -> None:
        """Run the agent, verify the device if it asks for a retry, end the
        incident (module doc of robofast/escalation.py)."""
        try:
            try:
                res = await run_agent(pol, context)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                res = AgentResult(None, "", error=repr(exc))
        except asyncio.CancelledError:
            inc.agent = "interrupted: the sequencer stopped while the agent worked"
            self._end_escalation(unit, inc, "the sequencer stopped")
            raise
        inc.agent_summary = res.summary
        why: str | None
        if res.error is not None:
            inc.agent = f"could not run: {res.error}"
            why = "the agent could not run"
        elif res.timed_out:
            inc.agent = f"timed out after {pol.timeout:g} s (killed)"
            why = "the agent timed out"
        elif res.exit != 0:
            inc.agent = f"exited {res.exit} (could not fix it)"
            why = "the agent could not fix it"
        else:
            inc.agent = "exited 0 (asks for a retry)"
            try:
                await self._verify_device(
                    unit, inc.device, cooling_fault=is_cooling_fault(inc.error)
                )
                why = None
            except Exception as exc:
                why = f"robofast's own check after the agent failed: {str(exc)[:200] or exc!r}"
        self._end_escalation(unit, inc, why)

    async def _verify_device(
        self, unit: TelescopeUnit, kind: str, *, cooling_fault: bool = False
    ) -> None:
        """Robofast's own check that ``kind`` answers (and, a PWI telescope,
        is usable; a camera after a cooling fault, back at its setpoint),
        never the agent's word: a fresh connection, read through a grant of
        its own."""
        if kind == "guider" and unit.recovery is not None:
            reconnect, probe = self._guider_access(unit)
            await unit.recovery.verify(kind, reconnect=reconnect, probe=probe)
            return
        owner = self._owner(unit, kind)
        if owner is None:
            raise RuntimeError(f"no {kind} to verify")
        grant = owner.grant(f"{self.name}/escalation")
        try:
            owner.reconnect("escalation")
            if unit.recovery is None or kind not in unit.recovery.policies:
                # No ladder for it: it must answer (a read of its member).
                await asyncio.wait_for(grant.get(VERIFY_MEMBER.get(kind, "Connected")), 70.0)
                return
            await unit.recovery.verify(
                kind,
                reconnect=lambda: owner.reconnect("escalation"),
                probe=lambda member: grant.get(member),
                call=lambda member, *args: grant.call(member, *args),
            )
            if cooling_fault and kind == "camera" and unit.cooling is not None:
                async with asyncio.timeout(unit.cooling.config.recovery_settle + 30.0):
                    await self._cooling_settle(unit, grant, "escalation")
        finally:
            grant.revoke("escalation verified")

    @staticmethod
    def _owner(unit: TelescopeUnit, kind: str) -> DeviceOwner | None:
        return {
            "telescope": unit.telescope,
            "camera": unit.camera,
            "focuser": unit.focuser,
            "rotator": unit.rotator,
            "filterwheel": unit.filterwheel,
            "calstage": unit.calstage,
        }.get(kind)

    def _end_escalation(self, unit: TelescopeUnit, inc: Incident, why: str | None) -> None:
        """The agent is done: rejoin (``why`` None: the device was verified)
        or give up for the night; either way one summary for a person."""
        unit.escalation = None
        if why is None:
            inc.finish("recovered", "the device answered robofast's own check")
            # The ladder is not reset: the agent's fix is proven by the next
            # science step, as a rung's is (robofast/recovery.py).
            if unit.sitting_out is not None:
                self._rejoin(unit, f"escalation {inc.id}: the agent's retry, verified", let_in=True)
            else:
                unit.no_errors()
                unit.retry_at = time.monotonic()
        elif inc.device == "camera" and is_cooling_fault(inc.error):
            # Not the telescope: only its camera is out (module doc).
            inc.finish("dropped", why)
            self._disable_camera(
                unit,
                f"{_fault_text(inc.error)}; recovery ladder exhausted; escalation: {inc.agent}",
            )
        else:
            inc.finish("dropped", why)
            what = "the same error again and again" if inc.repeat else "recovery ladder exhausted"
            self._sit_out(
                unit,
                f"{what} ({inc.device}); escalation: {inc.agent}",
                inc.device,
                readmit_required=inc.repeat,
            )
        self._incident_done(unit, inc)
        unit.rejoin.set()

    def _incident_done(self, unit: TelescopeUnit, inc: Incident) -> None:
        """The incident's one summary for a person: the status snapshot
        carries it to the console and the notifier (docs/notifier.md)."""
        log.error("%s: %s\n%s", unit.name, inc.text, inc.summary())
        self._event(
            "incident",
            telescope=unit.name,
            device=inc.device,
            incident=inc.id,
            outcome=inc.outcome,
            agent=inc.agent,
            level=inc.level,
            summary=inc.summary()[:4000],
        )

    async def _wait_for(
        self,
        probe: Callable[[], Awaitable[Any]],
        done: Callable[[Any], bool],
        timeout: float,
        *,
        what: str,
    ) -> Any:
        """Poll ``probe()`` until ``done(value)``; ``what``: the device member
        waited on, as ``"<owner name>.<member>"`` (``"t4.telescope.Slewing"``).
        On timeout the TimeoutError names it: the recovery ladder finds the
        failed device in the error text (RecoveryLadder.device_for), and a bare
        ``TimeoutError()`` names none, so no ladder ran and the third one
        escalated with nothing tried (T4 n20261224, 06:43 UTC: a mount that
        crept instead of slewing)."""
        try:
            async with asyncio.timeout(timeout):
                while True:
                    value = await probe()
                    if done(value):
                        return value
                    await asyncio.sleep(self.config.poll_interval)
        except TimeoutError as exc:
            raise TimeoutError(f"{what}: not done within {timeout:g} s") from exc

    async def _observe(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
    ) -> None:
        sid = str(obs.spectrum["id"]) if obs.spectrum and "id" in obs.spectrum else None
        if sid is None:
            await self._observe_body(state, unit, tel, cam, obs, taken)
            return
        # Feed partners see who is still preparing this spectrum (module
        # doc, "Spectra": spectrum_partner_wait).
        self._spectrum_left.get(sid, set()).discard(unit.name)
        self._spectrum_preparing.setdefault(sid, set()).add(unit.name)
        assert obs.spectrum is not None
        remote = bool(obs.spectrum.get("remote"))
        leads = not remote and (obs.spectrum.get("leader") or unit.name) == unit.name
        announcing: asyncio.Task | None = None
        try:
            if remote:
                # Announced (and kept fresh) while it slews, focuses and
                # acquires, so the leader waits for it as for its own.
                announcing = asyncio.create_task(
                    self._board_announce(sid, unit.name), name=f"{self.name}-{unit.name}-announce"
                )
                self._board_announcing[(sid, unit.name)] = announcing
            elif leads and self._shared():
                await self._board_open(state, unit, obs, sid)
            await self._observe_body(state, unit, tel, cam, obs, taken)
        finally:
            if remote:
                self._board_announcing.pop((sid, unit.name), None)
                await stop_task(announcing, self.config.cancel_ack_timeout)
                await self._board_feed(sid, unit.name, "left")
            elif leads:
                # Its feeders in other enclosures learn whether the frame
                # was taken (they credit their own plan only if it was).
                await self._board_end(sid, unit.name, self._spectra_done.get(sid, "left"))
            self._spectrum_preparing.get(sid, set()).discard(unit.name)
            self._spectrum_left.setdefault(sid, set()).add(unit.name)
            session = state.spectra.get(sid)
            if session is not None:
                session.pulse()
            if len(self._spectrum_left) > 200:  # bounded: the oldest go
                for k in list(self._spectrum_left)[:100]:
                    if not self._spectrum_preparing.get(k):
                        self._spectrum_left.pop(k, None)
                        self._spectrum_preparing.pop(k, None)

    def _partner_preparing(self, sid: str, telescope: str) -> bool:
        return telescope in self._spectrum_preparing.get(sid, ())

    def _partner_left(self, sid: str, telescope: str) -> bool:
        return telescope in self._spectrum_left.get(sid, ())

    async def _observe_body(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
    ) -> None:
        gen = state.gen
        if self._sequence_cleanups.get(unit.name):
            # A sequence cut short (a preemption) still cleaning up: let it
            # finish (bounded) before anything else uses its devices.
            report = CleanupReport(gen, [unit.name])
            await self._cleanup_sequences(unit.name, report)
            if report.errors:
                raise ObservationFailed(f"{obs.name}: {'; '.join(report.errors)}")
        self._event("target_start", gen=gen, telescope=unit.name, target=obs.name)
        if obs.light and state.lease is None:
            raise RuntimeError(f"{obs.name}: light frames in a closed generation")
        handler = OBSERVATION_KINDS[obs.kind]
        if handler.camera:
            self._camera_usable(unit)
        run = KindRun(self, state, unit, tel, cam, obs, taken)
        if handler.stage == "before_setup":
            await handler.run(run)
            return
        if (
            handler.spectrograph
            and self.spectrograph_down is not None
            and not (obs.spectrum and obs.spectrum.get("leader") not in (None, unit.name))
        ):
            raise SpectrographFault(f"the spectrograph is marked down: {self.spectrograph_down}")
        if obs.light and await tel.get("AtPark"):
            await tel.call("Unpark")
        port = self._port_for(unit, obs)
        if port is not None:
            await self._select_port(state, unit, tel, port)
        if obs.filter is not None:
            await self._select_filter(state, unit, obs.filter)
        if obs.calstage is not None:
            # Before any lamp is switched on (_lamp_frames), so no lamp
            # light reaches the fibers through the wrong path.
            await self._select_calstage(state, unit, obs.calstage)
        if obs.light and unit.focus_restore is not None:
            await self._restore_focus(state, unit)
        if obs.light:
            assert state.lease is not None
            await tel.set("Tracking", True)
            await state.lease.wait_open()
            if handler.stage == "before_slew":
                await handler.run(run)
                return
            ra, dec = obs.ra_hours, obs.dec_deg
            if obs.follow is not None:
                # One way to follow a moving target: the mount's rates. A
                # mount without them cannot (the PWI and TCS servers today).
                if not (
                    await tel.get("CanSetRightAscensionRate")
                    and await tel.get("CanSetDeclinationRate")
                ):
                    raise Unsupported(
                        f"{unit.name}: the mount cannot set tracking rates, so it cannot"
                        f" follow {obs.name}"
                    )
                ra, dec = _follow_place(obs, self.clock())
            if ra is None or dec is None:
                lst = await tel.get("SiderealTime")
                lat = await tel.get("SiteLatitude")
                ra, dec = (lst - 0.5) % 24.0, max(-89.0, min(89.0, lat - 10.0))
            await self._slew(state, unit, tel, obs, ra, dec)
            self._event("on_target", gen=gen, telescope=unit.name, ra=ra, dec=dec)
            if unit.adc is not None:
                await self._adc_track(state, unit)
            if obs.guide:
                # Stopped in _observe_preemptible's finally and in cleanup.
                if unit.guider is None:
                    raise Unsupported(f"{unit.name} has no guider ({obs.name} asks to guide)")
                if handler.fiber:
                    await self._locate_fiber(state, unit)
                acq = (obs.spectrum or {}).get("acquisition") or {}
                extra: dict[str, Any] = {}
                how = {k: acq[k] for k in ACQ_KEYS if k in acq}
                if how:
                    extra["acquisition"] = how
                sigma = self._pointing_sigma(unit, port)
                if sigma is not None:
                    extra["pointing_sigma"] = sigma
                if obs.guide_offset is not None:
                    extra["offset_guide"] = obs.guide_offset
                if acq.get("exposure") is not None:
                    extra["exposure"] = float(acq["exposure"])
                if obs.spectrum:
                    await self._fau_autofocus(state, unit, obs, port)
                unit.guide_params = {
                    "dec": dec,
                    "target_radec": [ra * 15.0, dec],
                    "unambiguous": bool(acq.get("unambiguous", False)),
                    **extra,
                }
                try:
                    st = await unit.guider.start(**unit.guide_params)
                except AcquisitionFailed as exc:
                    self._acquisition_failed(state, unit, obs, exc)
                unit.acquisition_failed_targets.clear()
                done = (st or {}).get("acquisition") if isinstance(st, dict) else None
                rot = (
                    ((st or {}).get("rotation") or {}).get("last") if isinstance(st, dict) else None
                )
                self._acquired(unit, done, rot)
                self._acquisition_sample(unit, obs, port, st)
                offset = (st or {}).get("offset_guide") if isinstance(st, dict) else None
                self._event(
                    "guiding",
                    gen=gen,
                    telescope=unit.name,
                    target=obs.name,
                    guide_mode="offset" if offset else "annulus",
                    **(
                        {}
                        if not offset
                        else {"guide_star": offset.get("star"), "guide_offset": offset.get("now")}
                    ),
                    **(
                        {}
                        if not done
                        else {
                            "acq_method": done.get("method"),
                            "acq_stars": done.get("stars"),
                            "acq_trace": done.get("trace"),
                        }
                    ),
                )
            run.ra, run.dec = ra, dec
        await handler.run(run)

    def _acquisition_sample(
        self, unit: TelescopeUnit, obs: Observation, port: str | None, st: Any
    ) -> None:
        """Keep the guider's acquisition as a pointing sample
        (docs/pointing_model.md, "Acquisition samples"): measured, never
        applied, and never a reason for the observation to fail."""
        try:
            d = st.get("acquisition_sample") if isinstance(st, dict) else None
            if not d:
                return
            from robofast.acqpointing import sample_from_guider

            sample = sample_from_guider(d, unit.name, port=port or d.get("port"))
            sp = d.get("sky_pa") or {}
            self._event(
                "acquisition_sample",
                telescope=unit.name,
                target=obs.name,
                port=port or d.get("port"),
                star_px=d.get("star_px"),
                target_px=d.get("target_px"),
                correction=d.get("correction"),
                rotator=sp.get("rotator"),
                skypa=sp.get("skypa"),
                iterations=d.get("iterations"),
                seconds_to_capture=d.get("seconds_to_capture"),
            )
            if sample is None:
                return
            log_ = getattr(unit.pointing, "samples", None) if unit.pointing is not None else None
            if log_ is None:
                log_ = self.acquisition_samples
            if log_ is not None:
                log_.append(sample)
        except Exception as exc:
            log.warning("%s: acquisition sample not kept: %r", unit.name, exc)

    async def _slew(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        obs: Observation,
        ra: float,
        dec: float,
    ) -> None:
        """Slew to (``ra`` hours, ``dec`` deg) through the pointing model
        (:meth:`_goto`)."""
        cra, cdec = ra, dec
        if unit.pointing is not None:
            await self._vendor_model_off(state, unit, tel)
            lst = float(await tel.get("SiderealTime"))
            cra, cdec, applied = unit.pointing.command(
                ra, dec, lst, self._port_for(unit, obs), self.clock(), guided=obs.guide
            )
            self._event(
                "pointing_applied",
                gen=state.gen,
                telescope=unit.name,
                ra=ra,
                dec=dec,
                commanded_ra=round(cra, 7),
                commanded_dec=round(cdec, 6),
                **applied,
            )
        await self._goto(state, unit, tel, cra, cdec)

    async def _goto(
        self, state: _Generation, unit: TelescopeUnit, tel: Grant, ra: float, dec: float
    ) -> None:
        """Every slew to coordinates: the slew guard, then the slew, waited
        out. Rates a moving target left set (their reset failed) are set back
        to 0 first, or the slew fails: nothing else is ever tracked at a
        comet's rates."""
        if unit.follow_rates:
            await tel.set("RightAscensionRate", 0.0)
            await tel.set("DeclinationRate", 0.0)
            unit.follow_rates = False
            self._event("follow_rates_reset", gen=state.gen, telescope=unit.name, late=True)
        await self.slew_guard.check_slew(unit.name, ra, dec)
        await tel.call("SlewToCoordinatesAsync", ra, dec)
        await self._wait_for(
            lambda: tel.get("Slewing"),
            lambda s: not s,
            self.config.slew_timeout,
            what=_member(tel, "Slewing"),
        )
        # The mount slewed where it was sent: a science step, so a rung that
        # brought it back held (robofast/recovery.py; JDE 2026-12-26).
        if unit.recovery is not None:
            unit.recovery.proven("telescope")

    async def _follow(
        self, state: _Generation, unit: TelescopeUnit, tel: Grant, obs: Observation, index: int
    ) -> None:
        """Before exposure ``index`` of a moving target: set the mount's RA/Dec
        rates to its motion at the exposure's middle (docs/moving_targets.md).
        The mount was pointed at it when the observation started, and checked
        then to take rates (:meth:`_observe`)."""
        assert obs.follow is not None
        mid = self.clock() + timedelta(seconds=obs.exptime / 2.0)
        ra, dec = _follow_place(obs, mid)
        dra, ddec = _follow_rate(obs, mid)
        # ASCOM: RightAscensionRate in seconds of RA per sidereal second,
        # DeclinationRate in arcsec per SI second.
        ra_rate = dra / math.cos(math.radians(dec)) / 15.0 * sky.SIDEREAL
        unit.follow_rates = True  # before the set: a failure still resets
        await tel.set("RightAscensionRate", ra_rate)
        await tel.set("DeclinationRate", ddec)
        self._event(
            "follow",
            gen=state.gen,
            telescope=unit.name,
            index=index,
            ra=round(ra, 7),
            dec=round(dec, 6),
            rate_arcsec_s=[round(dra, 7), round(ddec, 7)],
        )

    async def _follow_end(self, state: _Generation, unit: TelescopeUnit, tel: Grant) -> None:
        """A moving target's observation ended: the mount's rates back to 0
        (sidereal), bounded, never raises; if that fails they stay marked
        set, and the next slew resets them before it moves (:meth:`_goto`)."""
        if not unit.follow_rates:
            return
        try:
            async with asyncio.timeout(10.0):
                await tel.set("RightAscensionRate", 0.0)
                await tel.set("DeclinationRate", 0.0)
            unit.follow_rates = False
            self._event("follow_rates_reset", gen=state.gen, telescope=unit.name)
        except Exception as exc:  # still set: the next slew resets them first (_goto)
            log.error("%s: resetting the tracking rates: %r", unit.name, exc)
            self._event(
                "follow_rates_reset_failed", gen=state.gen, telescope=unit.name, error=repr(exc)
            )

    async def _expose_frames(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
        check: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """``obs.count`` exposures where the telescope points now (saved,
        with imaging), stopping at a readout boundary when preempted.
        ``check`` runs before each exposure (and may raise to stop)."""
        cfg = self.config
        gen = state.gen
        imaging = self.imaging
        # A lamp frame takes no sky light but opens the shutter on the lamp.
        shutter = obs.light or OBSERVATION_KINDS[obs.kind].shutter
        for i in range(obs.count):
            self._camera_usable(unit)
            if imaging is not None:
                imaging.check(unit.name)  # a lost frame stops the telescope first
            if check is not None:
                await check()
            if obs.guide and obs.light and unit.guider is not None:
                try:
                    await unit.guider.check()
                except GuiderError as exc:
                    # Guiding lost: acquire again; the telescope's error
                    # only if it cannot (module doc, "Guiding lost").
                    await self._restart_guiding(state, unit, obs, exc)
            if obs.follow is not None and obs.light:
                await self._follow(state, unit, tel, obs, i)
            cooled = None
            if unit.cooling is not None:
                cooled = await self._cooling_check(state, unit, cam, light=obs.light)
            # From here until it is read out (downloaded, with imaging), a
            # "now-after-readout" preemption waits for this exposure.
            unit.exposing = True
            try:
                host_start = self.clock()
                await cam.call("StartExposure", obs.exptime, shutter)
                self._event(
                    "exposure_started", gen=gen, telescope=unit.name, index=i, exptime=obs.exptime
                )
                exposure = None
                if imaging is not None:
                    exposure = await imaging.exposure_started(
                        unit.name,
                        tel,
                        obs,
                        index=i,
                        host_start=host_start,
                        sequencer=self.name,
                        generation=gen,
                        ids=self._ids(unit.name),
                    )
                await self._wait_for(
                    lambda: image_ready(cam.get),
                    bool,
                    obs.exptime + cfg.readout_margin,
                    what=_member(cam, "ImageReady"),
                )
                frame: Any = i
                if exposure is not None:
                    assert imaging is not None
                    frame = await imaging.exposure_done(unit.name, cam, exposure)
            finally:
                unit.exposing = False
            taken.append(frame)
            # A science frame read out: the camera proved itself (a rung that
            # brought it back held: robofast/recovery.py; JDE 2026-12-26).
            if unit.recovery is not None:
                unit.recovery.proven("camera")
            self.frames.append(
                {
                    "gen": gen,
                    "telescope": unit.name,
                    "index": i,
                    "target": obs.name,
                    "t": time.monotonic(),
                    **({"image": frame} if isinstance(frame, PendingFrame) else {}),
                    **({"ccd_settled": cooled.settled} if cooled is not None else {}),
                }
            )
            self._event("exposure_complete", gen=gen, telescope=unit.name, index=i)
            policy = unit.preempt_policy
            if policy in ("now-after-readout", "now") and i + 1 < obs.count:
                self._record_preemption(state, unit, policy, aborted=False)
                raise Preempted(policy)
        if imaging is not None and taken:
            # Complete means on disk: the plan records the paths.
            await imaging.flush(unit.name)

    # -- calibration lamps (docs/pulizzi.md) ----------------------------------------

    async def _lamp_frames(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
    ) -> None:
        """An ARC or LAMP_FLAT: the calibration stage, the lamp on, its
        warm-up, the frames, the lamp off -- also on any error, abort,
        preemption or cancellation (and the cleanup switches every lamp off
        again)."""
        setup, grant, name = unit.lamp_setup, state.lamps.get(unit.name), obs.lamp
        if setup is None or grant is None or unit.lamps is None:
            raise Unsupported(f"{unit.name} has no lamps ({obs.kind} with lamp {name!r})")
        assert name is not None
        spec = setup.lamps.get(name)
        if spec is None:
            raise Unsupported(f"{unit.name}: no lamp {name!r} (it has {sorted(setup.lamps)})")
        timeout = setup.switch_timeout
        outlets = await switch_status(grant, timeout, setup.status_action)
        outlet = outlets.get(name)
        if outlet is None or not outlet.get("lamp"):
            raise Unsupported(f"{unit.name}: its lamp switch has no lamp {name!r}")
        need = setup.duration(name, obs.exptime, obs.count)
        if need > float(outlet["max_on"]):
            raise ObservationFailed(
                f"{obs.name}: {obs.count} x {obs.exptime:g} s keeps lamp {name} on for about"
                f" {need:.0f} s, more than its max_on {float(outlet['max_on']):g} s:"
                " split it into shorter configurations"
            )
        if obs.calstage is None and spec.calstage is not None:
            await self._select_calstage(state, unit, spec.calstage)
        for other, o in outlets.items():
            if o.get("lamp") and o.get("on") and other != name:
                # One lamp's light at a time.
                await grant.call("SetSwitch", o["id"], False, timeout=timeout)
                self._event(
                    "lamp_off", gen=state.gen, telescope=unit.name, lamp=other, why="another lamp"
                )
        # Switching a lamp off is never harmful, so it does not go through
        # the generation's grant: a fence (cancellation) must not stop it.
        off_grant = unit.lamps.grant(f"{self.name}/lamp-off#{state.gen}")

        async def still_on() -> None:
            now = (await switch_status(grant, timeout, setup.status_action)).get(name) or {}
            if not now.get("on"):
                raise LampOff(f"lamp {name} went off (its max_on, or switched off by hand)")

        try:
            await grant.call("SetSwitch", outlet["id"], True, timeout=timeout)
            self._event("lamp_on", gen=state.gen, telescope=unit.name, lamp=name)
            if spec.warmup > 0:
                self._event(
                    "lamp_warmup",
                    gen=state.gen,
                    telescope=unit.name,
                    lamp=name,
                    seconds=spec.warmup,
                )
                await asyncio.sleep(spec.warmup)
            await self._expose_frames(state, unit, tel, cam, obs, taken, check=still_on)
            await still_on()  # the last frame had its lamp throughout
        except BaseException:
            await self._lamp_off(state.gen, unit.name, off_grant, outlet["id"], name, timeout)
            raise
        if not await self._lamp_off(state.gen, unit.name, off_grant, outlet["id"], name, timeout):
            raise LampOff(f"lamp {name} did not confirm off (the cleanup tries again)")

    async def _lamp_off(
        self, gen: int, telescope: str, grant: Grant, sid: int, name: str, timeout: float
    ) -> bool:
        """Switch one lamp off; bounded, and not abandoned if the caller is
        cancelled again. False (and a critical event) if it did not confirm."""
        task = asyncio.ensure_future(grant.call("SetSwitch", sid, False, timeout=timeout))
        task.add_done_callback(lambda t: grant.revoke("lamp frames over"))
        try:
            await shielded(task)
        except asyncio.CancelledError:
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            raise
        except Exception as exc:
            self._event(
                "lamp_off_failed",
                gen=gen,
                telescope=telescope,
                lamp=name,
                error=repr(exc),
                level="critical",
            )
            log.critical("%s: %s: lamp %s did not switch off: %r", self.name, telescope, name, exc)
            return False
        self._event("lamp_off", gen=gen, telescope=telescope, lamp=name, why="frames over")
        return True

    # -- config-defined sequences (docs/sequences.md) ----------------------------------

    async def _sequence(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
    ) -> None:
        """Run the config-defined sequence ``obs.sequence``: check it against
        the devices, run its steps, and always its cleanup (module doc of
        :mod:`robofast.sequences`)."""
        from robofast.sequences import SEQUENCE_STEPS, SequenceRun

        try:
            seq = self._sequence_for(obs)
        except ValueError as exc:
            raise ObservationFailed(f"{obs.name}: {exc}") from None
        if seq is None:
            raise ObservationFailed(
                f"{obs.name}: no sequence {obs.sequence!r} in this enclosure's config"
                f" (it has {sorted(self.sequences)})"
            )
        if not seq.runs_on(unit.name):
            raise ObservationFailed(f"{obs.name}: sequence {seq.name} is not for {unit.name}")
        r = SequenceRun(self, state, unit, tel, cam, obs, taken, seq)
        if any(s.type == "lamp" for s in (*seq.steps, *seq.cleanup)):
            await self._sequence_preflight_lamps(r)
        for step in (*seq.steps, *seq.cleanup):
            await SEQUENCE_STEPS[step.type].preflight(step.params, r)
        r.event("sequence_start", steps=len(seq.steps))
        try:
            for i, step in enumerate(seq.steps):
                r.event("sequence_step", index=i, step=step.type)
                await SEQUENCE_STEPS[step.type].run(step.params, r)
        except asyncio.CancelledError:
            await self._sequence_cleanup(r, background=True)
            raise
        except BaseException:
            await self._sequence_cleanup(r, background=False)
            raise
        else:
            await self._sequence_cleanup(r, background=False, strict=True)
        finally:
            r.revoke("sequence over")
        r.event("sequence_done", frames=len(taken))

    def _sequence_for(self, obs: Observation) -> Any:
        """The definition ``obs`` names (None: none), made again from its
        template with ``obs.sequence_params`` (an ARC or LAMP_FLAT request's
        exposure time and count): checked as at load (the lamps' ``max_on``
        too); ValueError if it cannot be."""
        seq = self.sequences.get(obs.sequence or "")
        if seq is None or not obs.sequence_params:
            return seq
        if seq.rebuild is None:
            raise ValueError(
                f"sequence {seq.name} is not made from a template: no parameters to set"
                f" ({sorted(obs.sequence_params)})"
            )
        return seq.rebuild(dict(obs.sequence_params))

    async def _sequence_preflight_lamps(self, r: Any) -> None:
        """The lamp switch's outlets, and each lamp's time on in the
        sequence against the switch's own ``max_on``."""
        unit, setup = r.unit, r.unit.lamp_setup
        if unit.lamps is None or setup is None:
            raise Unsupported(f"{unit.name} has no lamps (sequence {r.sequence.name})")
        r.outlets = await switch_status(r.grant("lamps"), setup.switch_timeout, setup.status_action)
        for lamp, seconds in r.sequence.lamp_time.get(unit.name, {}).items():
            limit = (r.outlets.get(lamp) or {}).get("max_on")
            if limit is not None and seconds > float(limit):
                raise ObservationFailed(
                    f"{r.obs.name}: sequence {r.sequence.name} keeps lamp {lamp} on for about"
                    f" {seconds:.0f} s, more than its max_on {float(limit):g} s: split it"
                )

    def _lamps_still_on(self, r: Any) -> Callable[[], Awaitable[None]]:
        """Before each lamp frame: every lamp the sequence has on still is."""
        setup = r.unit.lamp_setup

        async def check() -> None:
            now = await switch_status(r.grant("lamps"), setup.switch_timeout, setup.status_action)
            for lamp in r.lamps_on:
                if not (now.get(lamp) or {}).get("on"):
                    raise LampOff(f"lamp {lamp} went off (its max_on, or switched off by hand)")

        return check

    async def _sequence_lamp_off(self, r: Any, lamp: str, sid: int) -> None:
        """One lamp off, with a grant of its own (never fenced: switching a
        lamp off is never harmful); not abandoned if cancelled again."""
        setup = r.unit.lamp_setup
        grant = r.unit.lamps.grant(f"{self.name}/lamp-off#{r.gen}:{r.sequence.name}")
        if not await self._lamp_off(r.gen, r.unit.name, grant, sid, lamp, setup.switch_timeout):
            raise LampOff(f"lamp {lamp} did not confirm off (the cleanup tries again)")
        r.lamps_on.pop(lamp, None)

    async def _sequence_cleanup(self, r: Any, *, background: bool, strict: bool = False) -> None:
        """Every lamp the sequence switched on off (now), then its cleanup
        steps with grants of their own, all in one task started before
        anything is awaited: awaited, or -- cancelled -- finished in the
        background and waited for by the generation's cleanup. A second
        cancel (a TaskGroup passing the first on to its tasks a loop step
        later) can then never stop the cleanup from starting: it once
        landed during the lamp-off, before the cleanup steps' task existed,
        and the calibration stage stayed in. ``strict``: a cleanup that
        fails fails the observation."""
        task = asyncio.ensure_future(self._sequence_cleanup_all(r))
        if background:
            self._keep_sequence_cleanup(r, task)
            return
        try:
            problems = await shielded(task)
        except asyncio.CancelledError:
            self._keep_sequence_cleanup(r, task)
            raise
        if strict and problems:
            raise ObservationFailed(f"sequence {r.sequence.name}: cleanup: {'; '.join(problems)}")

    def _keep_sequence_cleanup(self, r: Any, task: asyncio.Future[list[str]]) -> None:
        """A cleanup left running: the generation's cleanup waits for it."""
        tasks = self._sequence_cleanups.setdefault(r.unit.name, set())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _sequence_cleanup_all(self, r: Any) -> list[str]:
        problems: list[str] = []
        for lamp, sid in list(r.lamps_on.items()):
            try:
                await self._sequence_lamp_off(r, lamp, sid)
            except LampOff as exc:
                problems.append(str(exc))
        return problems + await self._sequence_cleanup_steps(r)

    async def _sequence_cleanup_steps(self, r: Any) -> list[str]:
        from robofast.sequences import SEQUENCE_STEPS

        r.cleaning = True
        problems: list[str] = []
        try:
            for step in r.sequence.cleanup:
                try:
                    await asyncio.wait_for(
                        SEQUENCE_STEPS[step.type].run(step.params, r),
                        self.config.sequence_cleanup_timeout,
                    )
                except Exception as exc:
                    problems.append(f"{step.where}: {exc!r}")
                    r.event(
                        "sequence_cleanup_failed",
                        step=step.where,
                        error=repr(exc),
                        level="critical",
                    )
                    log.critical(
                        "%s: %s: sequence cleanup: %s: %r", self.name, r.unit.name, step.where, exc
                    )
        finally:
            r.revoke("sequence cleanup over")
        r.event("sequence_cleanup_done", ok=not problems)
        return problems

    async def _cleanup_sequences(self, name: str, report: CleanupReport) -> None:
        """A cancelled sequence's cleanup still running (the calibration
        stage on its way out): wait for it (bounded), then every lamp off."""
        tasks = list(self._sequence_cleanups.get(name, ()))
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=self.config.sequence_cleanup_timeout)
            for t in done:
                if not t.cancelled() and t.exception() is None and t.result():
                    report.errors.append(f"{name}: sequence cleanup: {'; '.join(t.result())}")
            if pending:
                report.errors.append(f"{name}: a sequence cleanup still running after the cleanup")
        await self._cleanup_lamps(name, report)

    # -- the ADC (docs/adc.md) ------------------------------------------------------

    async def _adc_track(self, state: _Generation, unit: TelescopeUnit) -> None:
        """ADC tracking on (it re-reads the telescope), then wait, bounded,
        for it to report ``Settled``. A failure or a timeout is a warning
        and the frames go ahead: the ADC sharpens the spectrum, it does not
        make it possible."""
        assert unit.adc is not None
        cfg = self.config
        grant = unit.adc.grant(f"{self.name}/adc#{state.gen}")
        t0 = time.monotonic()
        try:
            sw = unit.adc_switches
            await grant.call("SetSwitch", await sw.id(grant, "tracking"), True)
            settled = await sw.id(grant, "settled")
            await self._wait_for(
                lambda: grant.call("GetSwitch", settled),
                bool,
                cfg.adc_settle_timeout,
                what=_member(grant, "GetSwitch"),
            )
        except (DeviceError, TimeoutError) as exc:
            why = "not settled in time" if isinstance(exc, TimeoutError) else repr(exc)
            self._event(
                "adc_not_settled",
                gen=state.gen,
                telescope=unit.name,
                error=why,
                level="warning",
            )
            log.warning("%s: %s: ADC %s", self.name, unit.name, why)
            return
        finally:
            grant.revoke("adc settled")
        self._event(
            "adc_settled",
            gen=state.gen,
            telescope=unit.name,
            seconds=round(time.monotonic() - t0, 1),
        )

    async def _cleanup_adc(self, name: str, report: CleanupReport) -> None:
        """ADC tracking off: the server turns the prisms to neutral. Bounded;
        an error is reported, not raised."""
        unit = self.units.get(name)
        if unit is None or unit.adc is None:
            return
        grant = unit.adc.grant(f"{self.name}/cleanup-adc#{report.generation}")
        try:
            await grant.call("SetSwitch", await unit.adc_switches.id(grant, "tracking"), False)
        except DeviceError as exc:
            report.errors.append(f"{name}: ADC tracking off: {exc!r}")
        finally:
            grant.revoke("cleanup done")

    async def _cleanup_lamps(self, name: str, report: CleanupReport) -> None:
        """Every lamp of telescope ``name`` off (the switch's ``LampsOff``),
        with a grant of its own; bounded."""
        unit = self.units.get(name)
        if unit is None or unit.lamps is None or unit.lamp_setup is None:
            return
        grant = unit.lamps.grant(f"{self.name}/cleanup-lamps#{report.generation}")
        try:
            off = await lamps_off(grant, unit.lamp_setup.switch_timeout, unit.lamp_setup.off_action)
        except Exception as exc:
            report.errors.append(f"{name}: lamps off: {exc!r}")
            self._event(
                "lamp_off_failed",
                gen=report.generation,
                telescope=name,
                error=repr(exc),
                level="critical",
            )
            return
        finally:
            grant.revoke("cleanup done")
        if off:
            report.lamps_off += [f"{name}:{x}" for x in off]
            self._event("lamps_off", gen=report.generation, telescope=name, lamps=off)

    # -- sky flats (docs/skyflats.md) ---------------------------------------------

    async def _sky_flats(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
    ) -> None:
        """Twilight flats opposite the Sun (``kind="sky_flat"``)."""
        from robofast import skyflats
        from robofast.sky import Site, sky_now

        if unit.flats is None:
            raise Unsupported(f"{unit.name} has no sky_flats settings")
        over = dict(obs.flats or {})
        if "filters" in over and isinstance(over["filters"], list):
            over["filters"] = {f: unit.flats.filters.get(f, 1.0) for f in over["filters"]}
        try:
            cfg = replace(unit.flats, **over)
        except TypeError as exc:
            raise ObservationFailed(f"sky flats: {exc}") from exc
        site = Site(cfg.latitude, cfg.longitude)
        now = self.clock()
        ra_h, dec, _ = await asyncio.to_thread(skyflats.flat_spot, cfg.latitude, cfg.longitude, now)
        sky0 = await asyncio.to_thread(sky_now, site, now)
        evening = not sky0.sun_rising
        current: dict[str, str | None] = {"filter": None}

        def sun_alt() -> float:
            return sky_now(site, self.clock()).sun_alt

        async def expose(flt: str, exptime: float, off: tuple[float, float]) -> float:
            if unit.filterwheel is not None and current["filter"] != flt:
                await self._select_filter(state, unit, flt)
                current["filter"] = flt
            cosd = max(math.cos(math.radians(dec)), 1e-3)
            ra = (ra_h + off[0] / 3600.0 / 15.0 / cosd) % 24.0
            d = dec + off[1] / 3600.0
            await self._goto(state, unit, tel, ra, d)
            flat = replace(obs, filter=flt, object=f"skyflat {flt}", name=f"skyflat {flt}")
            image = await self._take_image(state, unit, tel, cam, flat, exptime, taken, flat=True)
            return float(np.median(image))

        async def wait(seconds: float) -> None:
            await asyncio.sleep(seconds)

        frames = await skyflats.take_flats(
            cfg,
            evening=evening,
            sun_alt=sun_alt,
            expose=expose,
            wait=wait,
            event=lambda what, **kw: self._event(what, telescope=unit.name, **kw),
        )
        self.flat_frames += [(unit.name, f) for f in frames]
        if self.imaging is not None and taken:
            await self.imaging.flush(unit.name)
        kept = sum(f.kept for f in frames)
        self._event(
            "sky_flats_done", gen=state.gen, telescope=unit.name, kept=kept, tried=len(frames)
        )
        if not kept:
            raise ObservationFailed("sky flats: no frame at a usable level")

    # -- acquisition (docs/acquisition.md) ---------------------------------------

    @staticmethod
    def _pointing_sigma(unit: TelescopeUnit, port: str | None) -> float | None:
        """The pointing model's cross-validated rms (arcsec), if robofast's
        model is in use: how far from the fiber the target can be."""
        pc = unit.pointing
        built = None if pc is None or not pc.enabled else pc.model_for(port)
        if built is None or not math.isfinite(built.cv_rms):
            return None
        return float(built.cv_rms)

    async def _fau_autofocus(
        self, state: _Generation, unit: TelescopeUnit, obs: Any, port: str | None = None
    ) -> None:
        """Focus with the guide camera before a spectrum (``fau_autofocus``);
        never fails the observation (module doc of the setting)."""
        focus = getattr(unit.guider, "autofocus", None)
        if not self.config.fau_autofocus or focus is None or unit.fau_autofocus_unconfigured:
            return
        acq = (obs.spectrum or {}).get("acquisition") or {}
        exptime = acq.get("exposure")
        mag, max_mag = acq.get("mag"), self.config.fau_autofocus_max_mag
        if mag is not None and max_mag is not None and float(mag) > max_mag:
            self._event(
                "fau_autofocus_skipped",
                gen=state.gen,
                telescope=unit.name,
                target=obs.name,
                why=f"target mag {float(mag):g} > {max_mag:g}: too faint to focus on",
            )
            return
        limit = self.config.fau_autofocus_max_exptime
        if exptime is not None and limit is not None and exptime > limit:
            # onsky 2026-12-11: V = 10.8 (15 s) at 2 s: 0 stars at every point.
            self._event(
                "fau_autofocus_skipped",
                gen=state.gen,
                telescope=unit.name,
                target=obs.name,
                why=f"acquisition exposure {exptime:g} s > {limit:g} s",
            )
            return
        name = unit.name
        now = time.monotonic()
        values, invalid = self.fau_focus.clean(name, self._fau_raw_values(name), now)
        focuser_now = await self._fau_focuser_position(unit)
        decision = self.fau_focus.decide(name, port, values, focuser_now, now, invalid)
        policy = self.config.fau_autofocus_policy
        if policy == "predict" and decision.would_skip:
            if await self._fau_focus_predicted(state, unit, obs, decision):
                return
        else:
            what = "fau_autofocus_shadow" if policy == "always" else "fau_autofocus_forced"
            self._event(what, gen=state.gen, target=obs.name, **decision.event())
        kw: dict[str, Any] = {} if exptime is None else {"target_exptime": float(exptime)}
        try:
            res = await focus(**kw, values=values)
        except GuiderError as exc:
            if "no autofocus config" in str(exc):
                unit.fau_autofocus_unconfigured = True
                self._event("fau_autofocus_unconfigured", telescope=unit.name)
                return
            self.fau_focus.measured(name, port, {"success": False}, values, time.monotonic())
            self._event(
                "fau_autofocus_failed",
                gen=state.gen,
                telescope=unit.name,
                target=obs.name,
                error=str(exc)[:300],
                level="warning",
            )
            return
        # Re-anchors only on an accepted measurement (success, a finite
        # focus, not ``accepted: false``): never on a prediction.
        self.fau_focus.measured(name, port, res, values, time.monotonic())
        measured = res.get("focus") if res.get("success") else None
        if decision.predicted is not None:
            err = (
                float(measured) - decision.predicted
                if isinstance(measured, int | float) and math.isfinite(measured)
                else None
            )
            self._event(
                "fau_autofocus_shadow_result",
                gen=state.gen,
                telescope=name,
                target=obs.name,
                predicted=round(decision.predicted, 1),
                measured=measured,
                error=None if err is None else round(err, 1),
                sigma=decision.event()["sigma"],
                would_skip=decision.would_skip,
            )
        self._event(
            "fau_autofocus",
            gen=state.gen,
            telescope=unit.name,
            target=obs.name,
            level="info" if res.get("success") else "warning",
            **{
                k: res.get(k)
                for k in (
                    "success",
                    "method",
                    "focus",
                    "focus_err",
                    "seeing",
                    "wall",
                    "message",
                    "fiber_focus_offset",
                    "fiber_focus_clamped",
                    "focuser_position",
                )
            },
        )

    def _fau_raw_values(self, telescope: str) -> dict[str, Any]:
        """The FAU focus prediction's values from the registry (term name
        -> the current value, None when missing or stale)."""
        snap = self.registry.snapshot()
        return {
            n: snap.current(term_source(n).replace("{tel}", telescope))
            for n in self.fau_focus.names(telescope)
        }

    async def _fau_focuser_position(self, unit: TelescopeUnit) -> float | None:
        """The FAU focuser's position now (the guider's read), or None."""
        read = getattr(unit.guider, "focuser_position", None)
        if read is None:
            return None
        try:
            async with asyncio.timeout(30.0):
                pos = float(await read())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("%s: %s: FAU focuser position: %r", self.name, unit.name, exc)
            return None
        return pos if math.isfinite(pos) else None

    async def _fau_focus_predicted(
        self, state: _Generation, unit: TelescopeUnit, obs: Any, decision: Any
    ) -> bool:
        """``fau_autofocus_policy: "predict"`` with nothing forcing a
        measurement: the focuser to the prediction plus the fiber focus
        offset (the guider's ``focus_predicted``, the same move as after an
        autofocus). True when done; False (measure instead) if it failed."""
        move = getattr(unit.guider, "focus_predicted", None)
        try:
            if move is None:
                raise GuiderError("the guider cannot move to a predicted focus")
            rec = await move(float(decision.predicted))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._event(
                "fau_autofocus_predict_failed",
                gen=state.gen,
                telescope=unit.name,
                target=obs.name,
                error=str(exc)[:300],
                level="warning",
            )
            return False
        rec = rec if isinstance(rec, dict) else {}
        pos = rec.get("focuser_position")
        self.fau_focus.skipped(unit.name, pos if isinstance(pos, int | float) else None)
        self._event(
            "fau_autofocus_skipped",
            gen=state.gen,
            target=obs.name,
            reason="predicted",
            why=f"predicted focus, sigma {decision.event()['sigma']}",
            **{
                k: rec.get(k)
                for k in ("fiber_focus_offset", "fiber_focus_clamped", "focuser_position")
            },
            **decision.event(),
        )
        return True

    def _focus_value_seen(self, v: Any) -> None:
        """A registry listener: each value's last change (the guards'
        staleness) and the guide star's FWHM (the drift monitor)."""
        now = time.monotonic()
        self.focus_guards.observe(v.name, v.value, now)
        if self.config.focus_drift_monitor and v.name.endswith(".guide_fwhm"):
            tel = v.name.split(".", 1)[0]
            hit = self.focus_drift.sample(tel, v.value, now)
            if hit is not None:
                self._event("focus_drift_suspected", **hit)

    async def _restart_guiding(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        obs: Observation,
        error: BaseException,
        **detail: Any,
    ) -> None:
        """``unit``'s guider gave up in the middle of ``obs`` (``error``):
        start it again on the same target (module doc, "Guiding lost"), up
        to ``guide_restarts`` failed restarts in a row (one that guided for
        less than ``guide_restart_hold`` counts); raise if it does not guide
        again (the telescope's error, as before)."""
        cfg = self.config
        guider, params = unit.guider, unit.guide_params
        if cfg.guide_restarts <= 0 or guider is None or params is None:
            raise error
        params = dict(params)
        if obs.follow is not None:
            ra, dec = _follow_place(obs, self.clock())  # a moving target: where it is now
            params.update(dec=dec, target_radec=[ra * 15.0, dec])
        self._event(
            "guide_lost",
            gen=state.gen,
            telescope=unit.name,
            target=obs.name,
            error=str(error),
            level="warning",
            **detail,
        )
        fails = 0
        since = unit.guide_restarted_at
        if since is not None and time.monotonic() - since < cfg.guide_restart_hold:
            fails = unit.guide_restart_fails + 1  # the last restart did not hold
        last: BaseException = error
        while fails < cfg.guide_restarts:
            await guider.stop("restarting the acquisition")  # bounded, never raises
            try:
                await guider.start(**params)
            except (GuiderError, AcquisitionFailed) as exc:
                last, fails = exc, fails + 1
                self._event(
                    "guide_restart_failed",
                    gen=state.gen,
                    telescope=unit.name,
                    target=obs.name,
                    failures=fails,
                    error=str(exc),
                    level="warning",
                    **detail,
                )
                continue
            unit.guide_restarted_at, unit.guide_restart_fails = time.monotonic(), fails
            self._event(
                "guide_restarted",
                gen=state.gen,
                telescope=unit.name,
                target=obs.name,
                failures=fails,
                **detail,
            )
            return
        unit.guide_restarted_at = None
        tail = "" if last is error else f" (last: {last})"
        raise GuiderError(
            f"{error}; guiding not restarted: {fails} failed restarts in a row{tail}"
        ) from error

    async def _restart_spectrum_guiding(
        self, state: _Generation, unit: TelescopeUnit, session: _Spectrum, error: BaseException
    ) -> None:
        """:meth:`_restart_guiding` for a telescope feeding ``session``: it
        stays in the feed while it acquires again, as during its guider's
        own re-acquisition, and the spectrum's record counts the restart; a
        spectrum that ends meanwhile ends the restart (module doc, "Guiding
        lost")."""
        session.restarting.add(unit.name)
        session.guide_restarts[unit.name] = session.guide_restarts.get(unit.name, 0) + 1
        session.pulse()
        restart = asyncio.ensure_future(
            self._restart_guiding(state, unit, session.obs, error, spectrum=session.id)
        )
        ended = asyncio.ensure_future(session.done.wait())
        try:
            await asyncio.wait({restart, ended}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ended.cancel()
            if not restart.done():
                restart.cancel()
                await asyncio.wait({restart}, timeout=self.config.cancel_ack_timeout)
            session.restarting.discard(unit.name)
            session.pulse()
        if restart.done() and not restart.cancelled():
            restart.result()  # raises if it could not guide again

    async def _wait_for_guiding(self, session: _Spectrum) -> None:
        """Never expose with nobody guiding (module doc, "Spectra"): while
        every telescope of the feed is restarting its guider, wait (each
        restart either guides again or drops the telescope out)."""
        while session.active() and not session.guided():
            await _wait_any([session.tick], self.config.spectrum_check_interval)

    def _acquisition_failed(
        self, state: _Generation, unit: TelescopeUnit, obs: Observation, exc: Exception
    ) -> None:
        """The guider works but could not put this target on the fiber:
        the target fails (counted towards its ``max_attempts``), not the
        telescope, so no device recovery and no give-up count. Only
        ``max_acquisition_failures`` different targets in a row make it the
        telescope's error (its pointing, a blocked view, the guide camera):
        then the guider's recovery ladder (it reconnects the guide camera,
        which sets its window again) and the give-up count."""
        unit.acquisition_failed_targets.add(obs.name)
        n, most = len(unit.acquisition_failed_targets), self.config.max_acquisition_failures
        self._event(
            "acquisition_failed",
            gen=state.gen,
            telescope=unit.name,
            target=obs.name,
            error=str(exc),
            in_a_row=n,
            level="warning",
        )
        if n >= most:
            unit.acquisition_failed_targets.clear()
            raise DeviceError(
                f"{unit.name}: acquisitions of {n} {ACQUISITIONS_FAILED}"
                f" (last {obs.name}: {exc}); the telescope's pointing or view?"
            ) from exc
        raise ObservationFailed(f"{obs.name}: {exc}") from exc

    def _acquired(
        self,
        unit: TelescopeUnit,
        done: dict[str, Any] | None,
        rotation: dict[str, Any] | None = None,
    ) -> None:
        """How the guider identified the target, and its acquisition's
        sky-PA check (docs/guider.md, "Rotation"): kept for the spectrum's
        record and the FITS headers (ACQMETH, ACQSTARS; ACQDPA, ACQDPAER,
        ACQSKYPA, ACQPAMIS)."""
        unit.acquisition = done
        if rotation:
            unit.acquisition = {**(done or {}), "rotation": rotation}
            try:
                self._rotator_home_verify(unit, rotation)
            except Exception:
                log.exception("%s: rotator home verification", unit.name)
            for name, value, kw, comment in (
                ("acq.dpa", rotation.get("theta_vs_config_deg"), "ACQDPA",
                 "Acq: measured - configured sky PA (deg)"),
                ("acq.dpa_err", rotation.get("sigma_deg"), "ACQDPAER",
                 "Acq: sky PA check uncertainty (deg)"),
                ("acq.skypa", rotation.get("skypa_measured_deg"), "ACQSKYPA",
                 "Acq: measured sky PA (deg)"),
                ("acq.pa_mismatch", bool(rotation.get("significant")), "ACQPAMIS",
                 "Acq: sky PA significantly off (skypa_mismatch)"),
            ):  # fmt: skip
                if value is not None:
                    self.registry.publish(
                        f"{unit.name}.{name}", value, max_age=None, keyword=kw, comment=comment
                    )
        if not done:
            return
        for name, value, kw, comment in (
            ("acq.method", done.get("method"), "ACQMETH", "How the target was identified"),
            ("acq.stars", done.get("stars"), "ACQSTARS", "Stars in the acquisition frame"),
        ):
            if value is not None:
                self.registry.publish(
                    f"{unit.name}.{name}", value, max_age=None, keyword=kw, comment=comment
                )

    # -- pointing model (docs/pointing_model.md) --------------------------------

    async def _vendor_model_off(self, state: _Generation, unit: TelescopeUnit, tel: Grant) -> None:
        """Switch the mount software's own pointing model off, once a
        generation, where robofast's replaces it (``pointing.vendor_off``)."""
        pc = unit.pointing
        if pc is None or not pc.vendor_off or unit.vendor_off_gen == state.gen:
            return
        await tel.call("Action", pc.vendor_off["action"], pc.vendor_off.get("parameters", ""))
        unit.vendor_off_gen = state.gen
        self._event("vendor_model_off", gen=state.gen, telescope=unit.name)

    async def _take_image(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        exptime: float,
        taken: list[Any],
        **mark: Any,
    ) -> np.ndarray:
        """One light exposure, saved (with imaging) and returned in FITS
        order (rows = y): what a calibration routine measures."""
        self._camera_usable(unit)
        imaging = self.imaging
        if imaging is not None:
            imaging.check(unit.name)
        i = len(taken)
        unit.exposing = True
        try:
            host_start = self.clock()
            await cam.call("StartExposure", exptime, True)
            self._event(
                "exposure_started", gen=state.gen, telescope=unit.name, index=i, exptime=exptime
            )
            exposure = None
            if imaging is not None:
                exposure = await imaging.exposure_started(
                    unit.name,
                    tel,
                    replace(obs, exptime=exptime),
                    index=i,
                    host_start=host_start,
                    sequencer=self.name,
                    generation=state.gen,
                    ids=self._ids(unit.name),
                )
            await self._wait_for(
                lambda: image_ready(cam.get),
                bool,
                exptime + self.config.readout_margin,
                what=_member(cam, "ImageReady"),
            )
            if exposure is not None:
                assert imaging is not None
                frame: Any = await imaging.exposure_done(unit.name, cam, exposure, keep_image=True)
                image, frame.image = frame.image, None
            else:
                frame = i
                image = await cam.get("ImageArray", timeout=self.config.readout_margin)
        finally:
            unit.exposing = False
        taken.append(frame)
        self.frames.append(
            {
                "gen": state.gen,
                "telescope": unit.name,
                "index": i,
                "target": obs.name,
                "t": time.monotonic(),
                **mark,
                **({"image": frame} if isinstance(frame, PendingFrame) else {}),
            }
        )
        self._event("exposure_complete", gen=state.gen, telescope=unit.name, index=i)
        data = image.data if isinstance(image, ImageArray) else np.asarray(image)
        return fits_order(data)

    async def _pointing_run(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
    ) -> None:
        """A pointing run (``kind="pointing_model"``): ``obs.count`` points
        over the sky, each slewed to with robofast's model off, exposed,
        plate-solved and recorded; then a model is built, saved and used."""
        pc = unit.pointing
        if pc is None or pc.solver is None or pc.catalog is None:
            raise Unsupported(
                f"{unit.name} cannot build a pointing model (no pointing entry with"
                " solver and catalog)"
            )
        run = {**POINTING_RUN_DEFAULTS, **pc.run, **(obs.pointing or {})}
        unknown = set(run) - set(POINTING_RUN_DEFAULTS)
        if unknown:
            raise ObservationFailed(f"pointing run: unknown settings {sorted(unknown)}")
        if run["terms"] is not None:
            # Checked before the telescope moves, not after the run's points.
            from robofast.pointing import ALTAZ_TERMS, EQUATORIAL_TERMS

            known = ALTAZ_TERMS if pc.mount == "altaz" else EQUATORIAL_TERMS
            terms = run["terms"]
            # A config error: never retried (a static plan re-queues a failure).
            if isinstance(terms, str) or not terms or any(t not in known for t in terms):
                raise Unsupported(
                    f"pointing run: terms {terms!r} must be a list of {pc.mount}"
                    f" TPOINT terms ({', '.join(known)})"
                )
            if run["min_points"] < len(terms):
                raise Unsupported(
                    f"pointing run: min_points {run['min_points']} cannot carry {len(terms)} terms"
                )
        await self._vendor_model_off(state, unit, tel)
        lst0 = float(await tel.get("SiderealTime")) * 15.0
        avoid = []
        if run["moon_distance"]:
            try:
                from robofast.sky import Site, offline_iers, sky_now

                offline_iers()
                moon = sky_now(Site(pc.latitude, pc.longitude), self.clock()).moon
                avoid.append((float(moon.ra.deg), float(moon.dec.deg), float(run["moon_distance"])))
            except Exception:
                log.exception("%s: the Moon's position for the pointing run", unit.name)
        grid = pointmodel.sky_grid(
            obs.count,
            min_alt=run["min_alt"],
            max_alt=run["max_alt"],
            latitude=pc.latitude,
            lst=lst0,
            avoid=avoid,
            max_hour_angle=run["max_hour_angle"],
            min_dec=run["min_dec"],
            max_dec=run["max_dec"],
        )
        binning = int(await cam.get("BinX"))
        self._event(
            "pointing_run_start",
            gen=state.gen,
            telescope=unit.name,
            port=obs.port,
            points=len(grid),
        )
        samples: list[pointmodel.Sample] = []
        pc.running = True
        try:
            for i, (az, alt) in enumerate(grid):
                lst = float(await tel.get("SiderealTime")) * 15.0
                ra, dec = pointmodel.grid_radec(az, alt, pc.latitude, lst)
                try:
                    await self._goto(state, unit, tel, ra / 15.0, dec)
                except SlewDenied as exc:
                    self._event("pointing_point_skipped", telescope=unit.name, i=i, why=str(exc))
                    continue
                if run["settle"]:
                    await asyncio.sleep(run["settle"])
                mra = float(await tel.get("RightAscension")) * 15.0
                mdec = float(await tel.get("Declination"))
                lst = float(await tel.get("SiderealTime")) * 15.0
                when = self.clock()
                image = await self._take_image(
                    state, unit, tel, cam, obs, obs.exptime, taken, pointing=True
                )
                mid = lst + 0.5 * obs.exptime * pointmodel.SIDEREAL_DEG_PER_S
                try:
                    sample = await asyncio.to_thread(
                        pointmodel.solve_sample,
                        image,
                        pc,
                        mra,
                        mdec,
                        mid,
                        when,
                        obs.port,
                        binning,
                    )
                except Exception as exc:  # SolveError, CatalogUnavailable
                    self._event(
                        "pointing_point_unsolved", telescope=unit.name, i=i, error=str(exc)[:200]
                    )
                    continue
                pc.add_sample(sample)
                samples.append(sample)
                self._event(
                    "pointing_point",
                    telescope=unit.name,
                    i=i,
                    az=round(az, 2),
                    alt=round(alt, 2),
                    error_arcsec=round(sample.error_arcsec, 2),
                )
            if self.imaging is not None and taken:
                await self.imaging.flush(unit.name)
        finally:
            pc.running = False
        if len(samples) < run["min_points"]:
            raise ObservationFailed(
                f"pointing run: {len(samples)} of {len(grid)} points solved"
                f" (at least {run['min_points']} needed)"
            )
        built = await asyncio.to_thread(
            pointmodel.build,
            samples,
            mount=pc.mount,
            latitude=pc.latitude,
            telescope=unit.name,
            port=obs.port,
            significance=run["significance"],
            min_points=run["min_points"],
            terms=run["terms"],
            when=self.clock(),
        )
        built.note = f"pointing run {obs.name}"
        pc.set_model(built)
        self.pointing_models.append(built)
        self._event(
            "pointing_model_built",
            gen=state.gen,
            telescope=unit.name,
            port=obs.port,
            terms=built.model.terms,
            rms_before=built.rms_before,
            rms_after=built.rms_after,
            cv_rms=built.cv_rms,
            n=built.n,
        )

    # -- rotator / PA calibration (docs/rotcal.md) ------------------------------

    async def _rotator_calibration(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
        ra: float,
        dec: float,
    ) -> None:
        """Measure the port's PA and parity against the rotator's mechanical
        angle on the current field, save it, use it (``kind="rotator_calibration"``)."""
        from robofast import rotcal
        from robofast.astrometry import solve_near

        setup = unit.pa_calibration
        if setup is None or setup.solver is None or setup.catalog is None:
            raise Unsupported(
                f"{unit.name} cannot calibrate its PA (no pa_calibration with solver and catalog)"
            )
        opts = dict(obs.rotator or {})
        rot = state.rotators.get(unit.name)
        angles = [float(a) for a in opts.get("angles", setup.angles)]
        start = None
        if rot is None:
            angles = angles[:1] or [0.0]
        else:
            start = float(await rot.get("MechanicalPosition"))
        binning = int(await cam.get("BinX"))
        cfg = replace(setup.solver, pa=None, flip=None)
        when = self.clock()
        # Solve near where the telescope points: the target, or the mount.
        if unit.pointing is None:
            ra0, dec0 = (
                float(await tel.get("RightAscension")) * 15.0,
                float(await tel.get("Declination")),
            )
        else:
            ra0, dec0 = ra * 15.0, dec

        async def move(angle: float) -> None:
            assert rot is not None
            await rot.call("MoveMechanical", angle)
            await self._wait_for(
                lambda: rot.get("IsMoving"),
                lambda m: not m,
                setup.move_timeout,
                what=_member(rot, "IsMoving"),
            )
            if setup.settle:
                await asyncio.sleep(setup.settle)
            self._event("rotator_moved", telescope=unit.name, mechanical=angle)

        async def expose() -> np.ndarray:
            return await self._take_image(
                state, unit, tel, cam, obs, obs.exptime, taken, calibration="pa"
            )

        def solve(image: np.ndarray) -> Any:
            return solve_near(image, setup.catalog, ra0, dec0, cfg, binning=binning, epoch=when)

        try:
            cal = await rotcal.calibrate(
                angles,
                move=move if rot is not None else None,
                expose=expose,
                solve=solve,
                telescope=unit.name,
                port=obs.port,
                sense=opts.get("sense", setup.sense),
                min_measurements=min(setup.min_measurements, len(angles)),
                event=lambda what, **kw: self._event(what, telescope=unit.name, **kw),
                source=f"rotator calibration {obs.name}",
            )
        except ValueError as exc:
            raise ObservationFailed(str(exc)) from exc
        finally:
            if rot is not None and start is not None:
                await move(start)
        setup.store.save(cal)
        self.pa_calibrations.append(cal)
        self._event(
            "pa_calibrated",
            gen=state.gen,
            telescope=unit.name,
            port=obs.port,
            offset=cal.offset,
            sense=cal.sense,
            flip=cal.flip,
            rms=cal.rms,
            n=cal.n,
        )
        if self.imaging is not None and taken:
            await self.imaging.flush(unit.name)

    # -- manual control (the observer console) -------------------------------

    async def _manual(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
    ) -> None:
        """An operator's manual session on this telescope (module doc,
        "Manual control"): run their commands, one at a time, until they
        release it. Its grants are this generation's, fenced like the rest:
        a revoked lease ends it at once."""
        hook = getattr(self.plan, "manual_session", None)
        session = hook(unit.name) if hook is not None else None
        if session is None:
            return  # released meanwhile
        holder = f"{self.name}/manual:{session.operator}#{state.gen}"
        mtel, mcam = unit.telescope.grant(holder), unit.camera.grant(holder)
        state.extra_grants += [mtel, mcam]
        self._event("manual_start", gen=state.gen, telescope=unit.name, operator=session.operator)
        session.started(state.gen)
        guiding = False
        released = False
        try:
            while True:
                cmd = await session.next()
                if cmd is None:
                    released = True
                    break
                op = cmd.get("op")
                try:
                    detail = await self._manual_command(state, unit, mtel, mcam, cmd, taken)
                except (LeaseRevoked, GrantRevoked) as exc:
                    session.result(cmd, False, f"interrupted: {exc}")
                    raise
                except asyncio.CancelledError:
                    session.result(cmd, False, "interrupted")
                    raise
                except Exception as exc:
                    session.result(cmd, False, f"{type(exc).__name__}: {exc}")
                    self._event(
                        "manual_command",
                        gen=state.gen,
                        telescope=unit.name,
                        op=op,
                        ok=False,
                        error=repr(exc),
                        level="warning",
                    )
                    continue
                guiding = op == "guide_start" or (guiding and op != "guide_stop")
                session.result(cmd, True, detail)
                self._event(
                    "manual_command", gen=state.gen, telescope=unit.name, op=op, ok=True, **detail
                )
        finally:
            lease = state.lease
            if released:
                why = "released"
            elif state.revoked or mtel.revoked or (lease is not None and lease.revoked.is_set()):
                why = "the lease was revoked"
            else:
                why = "interrupted"
            session.stopped(why)
            if guiding and unit.guider is not None:
                await unit.guider.stop("manual control ended")  # bounded, never raises
            # The session's grants end with it, not with the generation
            # (onsky 2026-12-10: revoked only at the next sequencer stop).
            for g in (mtel, mcam):
                if not g.revoked:
                    g.revoke(f"manual control ended ({why})")
                if g in state.extra_grants:
                    state.extra_grants.remove(g)
            self._event("manual_end", gen=state.gen, telescope=unit.name, why=why)
        await self._mount_after_manual(unit, tel)

    async def _mount_after_manual(self, unit: TelescopeUnit, tel: Grant) -> None:
        """An operator released ``unit`` back to robotic control
        (docs/console.md, "Manual control"): a mount they left faulted (PWI not
        connected to it, an axis disabled) is this telescope's error now,
        so its recovery ladder runs at once (n20261215: T4's PWI2 lost the
        mount in a manual session, the operator released it for the ladder,
        and no rung ever ran). A telescope with no telescope ladder, or not
        a PWI server, is not checked."""
        ladder = unit.recovery
        if ladder is None or "telescope" not in ladder.policies:
            return
        try:
            why = await ladder.mount_fault(
                lambda member: tel.get(member), lambda member, *args: tel.call(member, *args)
            )
        except DeviceError as exc:
            why = f"Status unreadable: {exc}"
        if why is not None:
            raise MountNotUsable(f"{unit.telescope.name}.Status after manual control: {why}")

    async def _manual_command(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        cmd: dict[str, Any],
        taken: list[Any],
    ) -> dict[str, Any]:
        op = cmd.get("op")
        lease = state.lease
        sky = op in ("slew", "offset", "guide_start") or (op == "expose" and cmd.get("light", True))
        if sky:
            if lease is None or lease.revoked.is_set():
                raise LeaseRevoked("no live lease")
            if not lease.opened.is_set():
                raise ManualRefused("the enclosure is not open yet")
        if op in ("slew", "offset"):
            if await tel.get("AtPark"):
                await tel.call("Unpark")
            await tel.set("Tracking", True)
            if op == "offset":
                ra = float(await tel.get("RightAscension"))
                dec = float(await tel.get("Declination"))
                cosd = max(1e-3, math.cos(math.radians(dec)))
                ra = (ra + float(cmd.get("east_arcsec", 0)) / 3600.0 / 15.0 / cosd) % 24.0
                dec = max(-90.0, min(90.0, dec + float(cmd.get("north_arcsec", 0)) / 3600.0))
            else:
                ra, dec = float(cmd["ra_hours"]), float(cmd["dec_deg"])
                if unit.pointing is not None:
                    # A target goes through robofast's pointing model like any
                    # other slew (an offset moves the mount from where it is).
                    await self._vendor_model_off(state, unit, tel)
                    lst = float(await tel.get("SiderealTime"))
                    pc = unit.pointing
                    ra, dec, _ = pc.command(ra, dec, lst, pc.port, self.clock())
            await self._goto(state, unit, tel, ra, dec)
            return {"ra_hours": round(ra, 6), "dec_deg": round(dec, 5)}
        if op == "focus":
            if state.focusers.get(unit.name) is None:
                raise Unsupported(f"{unit.name}: the sequencer moves no focuser here")
            af = self._focus_runner(state, unit, None, None, None, exposer=_no_exposures)
            if cmd.get("position") is not None:
                target = float(cmd["position"])
            else:
                target = float(await state.focusers[unit.name].get("Position")) + float(
                    cmd.get("delta", 0)
                )
            await af.move(target)
            return {"position": target}
        if op == "expose":
            light = bool(cmd.get("light", True))
            obs = Observation(
                f"manual-{unit.name}",
                exptime=float(cmd["exptime"]),
                count=int(cmd.get("count", 1)),
                light=light,
                object=str(cmd.get("object") or "manual"),
            )
            before = len(taken)
            await self._expose_frames(state, unit, tel, cam, obs, taken)
            files = [
                f.path for f in taken[before:] if isinstance(f, PendingFrame) and f.path is not None
            ]
            return {"frames": len(taken) - before, "files": files}
        if op in ("guide_start", "guide_stop"):
            if unit.guider is None:
                raise Unsupported(f"{unit.name} has no guider")
            if op == "guide_stop":
                await unit.guider.stop("operator")
                return {}
            await unit.guider.start(dec=float(await tel.get("Declination")))
            return {}
        raise ManualRefused(f"unknown manual command {op!r}")

    # -- autofocus ----------------------------------------------------------

    def _focus_runner(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        cam: Grant | None,
        port: str | None,
        filter: str | None,
        extra: dict[str, Any] | None = None,
        exposer: Any = None,
        sky_beside: Any = None,
    ) -> Autofocus:
        setup, fg = unit.autofocus, state.focusers.get(unit.name)
        if setup is None or fg is None:
            raise Unsupported(f"{unit.name} cannot autofocus (no focuser or autofocus config)")
        model = setup.model
        tel_name = unit.name

        def values() -> dict[str, float | None]:
            # Guarded (robofast.autofocus.ValueGuards): a value not believed
            # is missing, and its term drops out.
            snap = self.registry.snapshot()
            names = {*model.terms, *FOCUS_CONTEXT}
            sources = {n: term_source(n).replace("{tel}", tel_name) for n in names}
            raw = {n: snap.current(src) for n, src in sources.items()}
            return self.focus_guards.clean(raw, time.monotonic(), sources)[0]

        return Autofocus(
            unit.name,
            setup.config_for(port, filter, extra),
            fg,
            cam,
            exposer=exposer,
            store=setup.store,
            key=FocusStore.key(unit.name, port, filter),
            model=model,
            values=values,
            event=lambda what, **kw: self._event(what, gen=state.gen, **kw),
            clock=self.clock,
            sky_beside=sky_beside,
        )

    async def _read_altitude(self, unit: TelescopeUnit, tel: Grant) -> None:
        """The mount's altitude into the registry, for the focus model's
        gravity term (best effort, like the temperature)."""
        try:
            alt = float(await tel.get("Altitude"))
        except Exception as exc:
            self.registry.failed(f"{unit.name}.tel.alt", repr(exc))
            return
        self.registry.publish(
            f"{unit.name}.tel.alt",
            alt,
            max_age=300.0,
            unit="deg",
            keyword="ALT",
            comment="Altitude at exposure start",
        )

    async def _read_focuser(self, unit: TelescopeUnit, fg: Grant) -> None:
        """The focuser's temperature into the registry, for the focus model
        (best effort: a focuser without one just leaves the term out)."""
        try:
            temp = await fg.get("Temperature")
        except Exception as exc:
            self.registry.failed(f"{unit.name}.focuser.temperature", repr(exc))
            return
        self.registry.publish(
            f"{unit.name}.focuser.temperature",
            float(temp),
            max_age=300.0,
            unit="C",
            keyword="FOCTEMP",
            comment="Focuser temperature",
        )

    async def _autofocus(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
    ) -> None:
        """Focus ``unit`` on the current field (``obs.kind == "autofocus"``)."""
        extra = dict(obs.autofocus or {})
        calibrate = bool(extra.pop("calibrate", False))
        fg = state.focusers.get(unit.name)
        if fg is None or unit.autofocus is None:
            raise Unsupported(f"{unit.name} cannot autofocus (no focuser or autofocus config)")
        await self._read_focuser(unit, fg)
        await self._read_altitude(unit, tel)
        cfg = self.config
        imaging = self.imaging

        async def expose(exptime: float) -> np.ndarray:
            self._camera_usable(unit)
            if imaging is not None:
                imaging.check(unit.name)
            i = len(taken)
            unit.exposing = True
            try:
                host_start = self.clock()
                await cam.call("StartExposure", exptime, True)
                self._event(
                    "exposure_started", gen=state.gen, telescope=unit.name, index=i, exptime=exptime
                )
                exposure = None
                if imaging is not None:
                    exposure = await imaging.exposure_started(
                        unit.name,
                        tel,
                        replace(obs, exptime=exptime),
                        index=i,
                        host_start=host_start,
                        sequencer=self.name,
                        generation=state.gen,
                        ids=self._ids(unit.name),
                    )
                await self._wait_for(
                    lambda: image_ready(cam.get),
                    bool,
                    exptime + cfg.readout_margin,
                    what=_member(cam, "ImageReady"),
                )
                if exposure is not None:
                    assert imaging is not None
                    frame: Any = await imaging.exposure_done(
                        unit.name, cam, exposure, keep_image=True
                    )
                    image, frame.image = frame.image, None
                else:
                    frame = i
                    image = await cam.get("ImageArray", timeout=af.config.download_timeout)
            finally:
                unit.exposing = False
            taken.append(frame)
            self.frames.append(
                {
                    "gen": state.gen,
                    "telescope": unit.name,
                    "index": i,
                    "target": obs.name,
                    "t": time.monotonic(),
                    "autofocus": True,
                    **({"image": frame} if isinstance(frame, PendingFrame) else {}),
                }
            )
            self._event("exposure_complete", gen=state.gen, telescope=unit.name, index=i)
            data = image.data if isinstance(image, ImageArray) else np.asarray(image)
            return fits_order(data)

        async def sky_beside(t1: float, t2: float) -> tuple[np.ndarray, np.ndarray]:
            # The coarse mode's reference (robofast.autofocus): two frames
            # 2 deg away in declination, then back on the target.
            ra_h, dec = obs.ra_hours, obs.dec_deg
            if ra_h is None or dec is None:
                ra_h = float(await tel.get("RightAscension"))
                dec = float(await tel.get("Declination"))
            await self._goto(state, unit, tel, ra_h, dec + (2.0 if dec < 80.0 else -2.0))
            try:
                return await expose(t1), await expose(t2)
            finally:
                await self._goto(state, unit, tel, ra_h, dec)

        af = self._focus_runner(
            state, unit, cam, obs.port, obs.filter, extra, expose, sky_beside=sky_beside
        )
        unit.focus_restore = float(await fg.get("Position"))
        result = await (af.calibrate() if calibrate else af.run())
        # The run left the focuser at its new focus, or back where it started.
        unit.focus_restore = None
        unit.autofocus_results.append(result)
        publish_result(self.registry, unit.name, result)
        hook = getattr(self.plan, "autofocus_result", None)
        if hook is not None:
            try:
                hook(unit.name, obs, result.summary())
            except Exception:
                log.exception("%s: plan.autofocus_result(%s)", self.name, unit.name)
        if imaging is not None and taken:
            await imaging.flush(unit.name)
        if not result.success:
            raise ObservationFailed(f"autofocus: {result.message}")

    async def _restore_focus(self, state: _Generation, unit: TelescopeUnit) -> None:
        """Undo an autofocus that was cut short (the focuser was left defocused)."""
        target = unit.focus_restore
        if target is None or state.focusers.get(unit.name) is None:
            return
        af = self._focus_runner(state, unit, None, None, None, exposer=_no_exposures)
        await af.move(target)
        self._event("focus_restored", gen=state.gen, telescope=unit.name, position=target)
        unit.focus_restore = None

    def _ids(self, telescope: str) -> dict[str, Any]:
        """The plan's request ids for what ``telescope`` is observing (the
        dispatch scheduler's ``current()``), for the FITS header."""
        fn = getattr(self.plan, "current", None)
        try:
            cur = fn().get(telescope) if fn is not None else None
        except Exception:
            log.exception("%s: plan.current()", self.name)
            cur = None
        if not cur:
            return {}
        return {k: cur.get(k) for k in ("group", "request", "configuration")}

    @staticmethod
    def _port_for(unit: TelescopeUnit, obs: Observation) -> str | None:
        """The M3 port ``obs`` is taken through: the one it names, else the
        telescope's ``spectrum_port`` for a light frame of a fiber kind (a
        spectrum, leader or member), else None (the M3 stays where it is)."""
        if obs.port is not None:
            return obs.port
        if unit.spectrum_port is not None and obs.light:
            handler = OBSERVATION_KINDS.get(obs.kind)
            if handler is not None and handler.fiber:
                return unit.spectrum_port
        return None

    async def _select_port(
        self, state: _Generation, unit: TelescopeUnit, tel: Grant, port: str
    ) -> None:
        if unit.port_action is None:
            raise Unsupported(f"{unit.name} cannot select M3 port {port!r} (no port_action)")
        await tel.call("Action", unit.port_action, port, timeout=self.config.port_timeout)
        self._event("port_selected", gen=state.gen, telescope=unit.name, port=port)
        if self.imaging is not None:
            self.imaging.port_selected(unit.name, port)
        if port == unit.spectrum_port:
            await self._fau_derotate_stop(state, unit, tel, port)

    async def _fau_derotate_stop(
        self, state: _Generation, unit: TelescopeUnit, tel: Grant, port: str
    ) -> None:
        """The fiber port's rotator must not derotate (legacy
        ``cdk700.acquireTarget``: spectroscopy never derotates; only the
        imaging port does). PWI2 turns derotation back on when it restarts,
        so this is sent at every selection of the fiber port. A failure is a
        warning, not the observation's: the guider's live sky PA still
        follows a turning rotator, only less well."""
        try:
            out = await tel.call("Action", FAU_DEROTATE_ACTION, port, timeout=FAU_DEROTATE_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._event(
                "fau_derotate_failed",
                gen=state.gen,
                telescope=unit.name,
                port=port,
                error=f"{type(exc).__name__}: {exc}",
                level="warning",
            )
            return
        verified = None
        with contextlib.suppress(TypeError, ValueError, AttributeError):
            verified = json.loads(out).get("verified")
        self._event(
            "fau_derotate_stopped", gen=state.gen, telescope=unit.name, port=port, verified=verified
        )

    async def _select_named(
        self, fw: Grant, unit: TelescopeUnit, name: str, what: str, timeout: float
    ) -> int:
        """Move an Alpaca FilterWheel (a filter wheel, or the calibration
        stage) to the position called ``name``; returns its index."""
        names = list(await fw.get("Names"))
        if name not in names:
            raise Unsupported(f"{unit.name}: no {what} {name!r} in {names}")
        position = names.index(name)
        try:
            current = await fw.get("Position")
        except InvalidOperationException:
            # The calibration stage rests between named positions (moved by
            # an absolute move): any named move starts from there.
            current = None
        if current != position:
            await fw.set("Position", position)
            # Position reads -1 while the wheel moves.
            await self._wait_for(
                lambda: fw.get("Position"),
                lambda p: p == position,
                timeout,
                what=_member(fw, "Position"),
            )
        return position

    async def _select_calstage(self, state: _Generation, unit: TelescopeUnit, name: str) -> None:
        stage = state.calstages.get(unit.name)
        if stage is None:
            raise Unsupported(f"{unit.name} has no calibration stage (calstage {name!r})")
        await self._select_named(
            stage, unit, name, "calstage position", self.config.calstage_timeout
        )
        self._event("calstage_selected", gen=state.gen, telescope=unit.name, calstage=name)

    async def _select_filter(self, state: _Generation, unit: TelescopeUnit, name: str) -> None:
        fw = state.filterwheels.get(unit.name)
        if fw is None:
            raise Unsupported(f"{unit.name} has no filter wheel (filter {name!r})")
        position = await self._select_named(fw, unit, name, "filter", self.config.filter_timeout)
        self._event("filter_selected", gen=state.gen, telescope=unit.name, filter=name)
        if self.imaging is not None:
            self.imaging.filter_selected(unit.name, name, position)

    # -- spectra --------------------------------------------------------------------

    def _held(self) -> set[str]:
        """Telescopes an operator holds now (the plan's ``held``, from
        :class:`~robofast.console.hold.OperatorHold`)."""
        try:
            return set(getattr(self.plan, "held", None) or ())
        except Exception:
            return set()

    @property
    def night_rule(self) -> NightRule | None:
        """The site's night rule (robofast.clock): every night name the
        sequencer writes or asks for -- the frames, the sidecars, the raw
        spectrum file names -- comes from this one rule and the clock. The
        one given (sequencer_service.build gives the site's), else the
        spectrum sidecars', else the frames'."""
        if self._night_rule is not None:
            return self._night_rule
        if self.spectra is not None:
            return self.spectra.rule
        if self.imaging is not None:
            return self.imaging.store.rule
        return None

    def _night_name(self, when: datetime) -> str | None:
        """The night ``when`` belongs to (``n<YYYYMMDD>``), by the one night
        rule the frames and the spectrum sidecars use; None without one."""
        return None if self.night_rule is None else self.night_rule.name(when)

    # -- spectra shared across enclosures (docs/kiwispec.md, "Shared sessions") --

    def _shared(self) -> bool:
        return self.config.shared_spectra in ("lead", "follow") and hasattr(
            self.spectrograph, "session_view"
        )

    async def _board_call(self, what: str, *args: Any, **kw: Any) -> Any:
        """One session-board call, bounded; errors are logged, None returned.
        The board never fails a spectrum: without it, a leader exposes with
        its own telescopes and a follower waits."""
        try:
            async with asyncio.timeout(15.0):
                return await getattr(self.spectrograph, what)(*args, **kw)
        except SpectrographBusy:
            raise
        except Exception as exc:
            log.warning("%s: session board %s: %r", self.name, what, exc)
            return None

    async def _site_board(self) -> None:
        """Post this sequencer's heartbeat and hand the board's view to the
        plan, every ``shared_spectra_poll`` s; wake idle telescopes when
        another enclosure's spectrum forms, so they join it at once."""
        cfg = self.config
        seen: str | None = None
        while True:
            working = []
            if self._site_open:
                # Not a telescope sitting out or under an operator hold: with
                # none left, another enclosure leads (docs/kiwispec.md).
                held = self._held()
                working = [
                    self._spec_name(u.name)
                    for u in self.units.values()
                    if u.usable and u.guider is not None and u.name not in held
                ]
            await self._board_call("heartbeat", cfg.shared_spectra, working)
            view = await self._board_call("session_view")
            hook = getattr(self.plan, "set_site_session", None)
            if hook is not None:
                hook(
                    getattr(self.spectrograph, "client", self.name),
                    cfg.shared_spectra,
                    view,
                    cfg.shared_hold_open,
                )
            sess = (view or {}).get("session") or {}
            if (
                sess.get("state") == "forming"
                and sess.get("client") != getattr(self.spectrograph, "client", self.name)
                and sess.get("id") != seen
            ):
                seen = sess.get("id")
                self._event("shared_session_seen", session=seen, leader=sess.get("client"))
                for u in self.units.values():
                    u.wake.set()
            await asyncio.sleep(cfg.shared_spectra_poll)

    async def _board_open(
        self, state: _Generation, unit: TelescopeUnit, obs: Observation, sid: str
    ) -> None:
        """The leader opens its spectrum on the board before it slews, so the
        other enclosure's telescopes prepare in parallel. Another enclosure's
        live session: SpectrographBusy (the observation is interrupted)."""
        spec = obs.spectrum or {}
        info = {
            "request_id": None,
            "config_id": sid.split("#")[0],
            "spectrum": sid,
            "object": obs.object or obs.name,
            "target": spec.get("target"),
            "exptime": obs.exptime,
            "count": obs.count,
            "feed": [self._spec_name(t) for t in spec.get("feed") or [unit.name]],
        }
        join_until = time.time() + self.config.spectrum_ready_timeout
        opened = await self._board_call("open_session", info, join_until)
        if isinstance(opened, dict) and opened.get("id"):  # the last opener owns it
            self._board_ids[sid] = str(opened["id"])
            self._board_owner[sid] = unit.name
            self._event(
                "shared_session_open",
                gen=state.gen,
                telescope=unit.name,
                spectrum=sid,
                session=opened["id"],
            )

    async def _board_announce(self, sid: str, telescope: str) -> None:
        while True:
            await self._board_feed(sid, telescope, "announced")
            await asyncio.sleep(self.config.shared_spectra_poll)

    async def _board_end(self, sid: str, telescope: str, outcome: str) -> None:
        """End the board session of spectrum ``sid`` if ``telescope`` opened
        it (not a partner that finished first: the outcome is the frame's)."""
        if self._board_owner.get(sid) != telescope:
            return
        del self._board_owner[sid]
        bid = self._board_ids.pop(sid, None)
        if bid is not None:
            await self._board_call("end_session", bid, outcome)

    async def _board_feed(self, sid: str, telescope: str, state: str, **kw: Any) -> Any:
        return await self._board_call("session_feed", sid, self._spec_name(telescope), state, **kw)

    async def _board_pending(self, session: _Spectrum) -> set[str]:
        """Other enclosures' telescopes announced for ``session`` and not
        ready yet (as ``board:NAME``)."""
        if session.board is None:
            return set()
        view = await self._board_call("session_view")
        s = (view or {}).get("session") or {}
        if s.get("id") != session.board:
            return set()
        ready = set(s.get("fresh_ready") or [])
        if ready != set(session.remote_ready):
            session.remote_ready = sorted(ready)
            self._event("shared_session_ready", spectrum=session.id, remote=sorted(ready))
        return {f"board:{t}" for t in s.get("fresh_announced") or [] if t not in ready}

    async def _spectrum_remote(
        self, state: _Generation, unit: TelescopeUnit, tel: Grant, obs: Observation, bid: str
    ) -> None:
        """Feed another enclosure's spectrum (shared spectra): on target and
        guiding, report ready with this telescope's header snapshot and the
        target's astrometry, then watch the guider and the mount until the
        leader's session ends."""
        spec = obs.spectrum or {}
        await stop_task(
            self._board_announcing.pop((bid, unit.name), None), self.config.cancel_ack_timeout
        )
        name = _spec_object(obs.object or obs.name)
        local = _Spectrum(bid, obs, str(spec.get("leader")), set(), board=bid)
        local.grants[unit.name] = tel
        local.mark_ready(unit.name)
        header = await self._spectrum_header(local, [unit.name], name)
        me = self._spec_name(unit.name)
        snap = header["telescopes"].get(me)
        targets = _spec_astrometry(spec.get("target"), obs) or None

        async def ready() -> bool:
            out = await self._board_feed(bid, unit.name, "ready", header=snap, targets=targets)
            return out is not None

        if not await ready():
            self._event(
                "spectrum_missed", gen=state.gen, telescope=unit.name, spectrum=bid, why="started"
            )
            return
        self._event(
            "spectrum_joined",
            gen=state.gen,
            telescope=unit.name,
            spectrum=bid,
            leader=local.leader,
            remote=True,
        )
        unit.spectrum = bid
        watch = asyncio.create_task(
            self._spectrum_watch(state, unit, tel, local),
            name=f"{self.name}-{unit.name}-remote-watch",
        )
        # Whether the leader's frame was taken: the session's end outcome,
        # else (replaced before this telescope saw it end) whether it was
        # seen exposing.
        exposed, ended = False, None
        try:
            misses = 0
            while not watch.done():
                await asyncio.wait({watch}, timeout=self.config.shared_spectra_poll)
                if watch.done():
                    break
                view = await self._board_call("session_view")
                s = (view or {}).get("session") if view is not None else None
                if view is None:
                    misses += 1
                    if misses * self.config.shared_spectra_poll < 300.0:
                        continue
                    why = "session board unreadable"
                elif not s or s.get("id") != bid or s.get("state") == "ended":
                    why = None
                    if s and s.get("id") == bid:
                        ended = str(s.get("outcome"))
                else:
                    misses = 0
                    if s.get("state") == "forming":
                        await ready()  # keep this feeder fresh until it exposes
                    else:
                        exposed = True
                    continue
                if why is not None:
                    self._event(
                        "spectrum_remote_lost",
                        gen=state.gen,
                        telescope=unit.name,
                        spectrum=bid,
                        why=why,
                        level="warning",
                    )
                local.done.set()
                local.pulse()
                break
            try:
                await watch
            except Exception as exc:
                await self._board_feed(bid, unit.name, "dropped", why=repr(exc)[:200])
                raise
        finally:
            if not watch.done():
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)
            unit.spectrum = None
        if ended != "complete" and (ended is not None or not exposed):
            raise _RemoteSpectrumLost(f"{local.leader}'s spectrum {bid} ended: {ended or 'unseen'}")

    def _spec_name(self, telescope: str) -> str:
        return self.spectrograph_names.get(telescope, telescope)

    async def _locate_fiber(self, state: _Generation, unit: TelescopeUnit) -> None:
        """Find the fiber with the backlight (one telescope at a time: the
        backlight lights the whole fiber bundle); on failure, guide on the
        configured position (legacy did the same)."""
        locate = getattr(unit.guider, "locate", None)
        if not self.config.locate_fiber or locate is None:
            return
        async with self._locate_lock:
            try:
                x, y = await asyncio.wait_for(locate(), self.config.locate_timeout)
            except (GrantRevoked, LeaseRevoked):
                raise
            except Exception as exc:
                self._event(
                    "fiber_not_located",
                    gen=state.gen,
                    telescope=unit.name,
                    error=repr(exc),
                    level="warning",
                )
                log.warning("%s: %s: fiber not located (%r)", self.name, unit.name, exc)
                return
        self._event("fiber_located", gen=state.gen, telescope=unit.name, x=x, y=y)

    async def _spectrum(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        cam: Grant,
        obs: Observation,
        taken: list[Any],
    ) -> None:
        """``unit`` is on target and guiding: lead the spectrum, or feed the
        one another telescope leads (module doc, "Spectra")."""
        assert obs.spectrum is not None
        sid = str(obs.spectrum["id"])
        leader = obs.spectrum.get("leader") or unit.name
        if obs.spectrum.get("remote"):
            await self._spectrum_remote(state, unit, tel, obs, sid)
            return
        if leader != unit.name or sid in state.spectra:
            await self._spectrum_member(state, unit, tel, obs, sid)
            return
        if sid in self._spectra_done:
            self._event("spectrum_already_taken", gen=state.gen, telescope=unit.name, spectrum=sid)
            return
        if state.spectrograph is None:
            raise Unsupported(f"{unit.name}: no spectrograph ({obs.name} is a spectrum)")
        feed = [t for t in obs.spectrum.get("feed") or [] if t in self.units]
        held = self._held()
        expected = {
            t
            for t in feed
            if t != unit.name
            and t in state.working
            and t not in held
            and self.units[t].guider is not None
        }
        session = _Spectrum(sid, obs, unit.name, expected, board=self._board_ids.get(sid))
        state.spectra[sid] = session
        unit.spectrum = sid
        session.grants[unit.name] = tel
        session.mark_ready(unit.name)
        self._event(
            "spectrum_session",
            gen=state.gen,
            telescope=unit.name,
            spectrum=sid,
            feed=feed or [unit.name],
            waiting_for=sorted(expected),
        )
        watch = asyncio.create_task(
            self._spectrum_watch(state, unit, tel, session, cam),
            name=f"{self.name}-{unit.name}-spectrum-watch",
        )
        outcome = "failed"
        own_error: BaseException | None = None
        try:
            try:
                await self._spectrum_expose(state, unit, obs, session, taken, watch)
                outcome = "complete"
            finally:
                session.done.set()
                session.pulse()
                if not watch.done():
                    watch.cancel()
                await asyncio.wait({watch}, timeout=self.config.cancel_ack_timeout)
                if watch.done() and not watch.cancelled():
                    own_error = watch.exception()
        except Exception as exc:
            if own_error is not None and not isinstance(own_error, asyncio.CancelledError):
                raise own_error from exc  # the leader's own failure comes first
            raise
        finally:
            unit.spectrum = None
            state.spectra.pop(sid, None)
            self._spectra_done[sid] = outcome
        if own_error is not None:
            raise _LeaderDropped(own_error)

    async def _spectrum_member(
        self, state: _Generation, unit: TelescopeUnit, tel: Grant, obs: Observation, sid: str
    ) -> None:
        """Feed another telescope's spectrum: wait (bounded) for its leader to
        open it, join, and watch the guider and the mount until it ends."""
        cfg = self.config
        t0 = time.monotonic()
        leader = (obs.spectrum or {}).get("leader")
        session = state.spectra.get(sid)
        while session is None:
            waited = time.monotonic() - t0
            why = None
            if sid in self._spectra_done:
                why = "ended"
            elif leader is not None and self._partner_left(sid, leader):
                why = "leader_failed"  # its observation ended before the spectrum
            elif waited > cfg.spectrum_ready_timeout and not (
                leader is not None
                and self._partner_preparing(sid, leader)
                and waited <= max(cfg.spectrum_partner_wait, cfg.spectrum_ready_timeout)
            ):
                why = "ended"
            if why is not None:
                self._event(
                    "spectrum_missed", gen=state.gen, telescope=unit.name, spectrum=sid, why=why
                )
                return
            await asyncio.sleep(cfg.poll_interval)
            session = state.spectra.get(sid)
        if session.started or session.done.is_set():
            self._event(
                "spectrum_missed", gen=state.gen, telescope=unit.name, spectrum=sid, why="started"
            )
            return
        unit.spectrum = sid
        try:
            session.grants[unit.name] = tel
            session.mark_ready(unit.name)
            self._event(
                "spectrum_joined",
                gen=state.gen,
                telescope=unit.name,
                spectrum=sid,
                leader=session.leader,
            )
            await self._spectrum_watch(state, unit, tel, session)
        finally:
            unit.spectrum = None

    async def _spectrum_watch(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        tel: Grant,
        session: _Spectrum,
        cam: Grant | None = None,
    ) -> None:
        """While the spectrum lasts, check this telescope's guider and mount
        every ``spectrum_check_interval``; on a failure (or a preemption of a
        member) it drops out of the feed and the error is raised."""
        cfg = self.config
        guider = unit.guider
        assert guider is not None
        blip_since: float | None = None  # spectrum_grace: transient failures since
        try:
            while True:
                tick = session.tick
                if session.done.is_set():
                    return
                policy = unit.preempt_policy
                if (
                    unit.name != session.leader
                    and policy in ("now-after-readout", "now")
                    and not unit.exposing
                ):
                    session.drop(unit.name, f"preempted ({policy})")
                    self._record_preemption(state, unit, policy, aborted=False)
                    raise Preempted(policy)
                await _wait_any([session.done, tick], cfg.spectrum_check_interval)
                if session.done.is_set():
                    return
                if tick.is_set():
                    continue  # a change: look again before the periodic check
                try:
                    try:
                        await guider.check()
                    except GuiderError as exc:
                        if cfg.spectrum_grace > 0 and is_transient(exc):
                            raise  # a blip: ridden through below
                        # Guiding lost: acquire again, still in the feed.
                        await self._restart_spectrum_guiding(state, unit, session, exc)
                        continue
                    tracking = await tel.get("Tracking")
                except Exception as exc:
                    now = time.monotonic()
                    if cfg.spectrum_grace <= 0 or not is_transient(exc):
                        raise
                    if blip_since is None:
                        blip_since = now
                        self._event(
                            "spectrum_blip",
                            gen=state.gen,
                            telescope=unit.name,
                            spectrum=session.id,
                            error=repr(exc),
                            grace=cfg.spectrum_grace,
                            level="warning",
                        )
                    if now - blip_since > cfg.spectrum_grace:
                        raise
                    continue
                if blip_since is not None:
                    self._event(
                        "spectrum_blip_over",
                        gen=state.gen,
                        telescope=unit.name,
                        spectrum=session.id,
                        seconds=round(time.monotonic() - blip_since, 1),
                    )
                    blip_since = None
                if not tracking:
                    raise DeviceError(f"{unit.name} stopped tracking")
        except asyncio.CancelledError:
            session.drop(unit.name, "cancelled")
            raise
        except Preempted:
            raise
        except Exception as exc:
            session.drop(unit.name, repr(exc))
            self._event(
                "spectrum_dropped",
                gen=state.gen,
                telescope=unit.name,
                spectrum=session.id,
                error=repr(exc),
                level="warning",
            )
            if unit.name == session.leader and cam is not None:
                # The spectrum goes on without it: make this telescope safe
                # now (its error is handled once the spectrum ends).
                report = CleanupReport(state.gen, [unit.name])
                try:
                    await self._cleanup_unit(unit.name, tel, cam, report)
                except GrantRevoked:
                    pass  # fenced: the generation's cleanup takes over
                self._event(
                    "telescope_safed",
                    gen=state.gen,
                    telescope=unit.name,
                    aborted=bool(report.aborted),
                    parked=bool(report.parked),
                    errors=report.errors,
                )
            raise

    async def _spectrum_expose(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        obs: Observation,
        session: _Spectrum,
        taken: list[Any],
        watch: asyncio.Task,
    ) -> None:
        """The leader's part: wait for the feed, then take ``obs.count``
        spectra while at least one telescope of the feed is guiding."""
        cfg = self.config
        assert obs.spectrum is not None and state.spectrograph is not None
        t0 = time.monotonic()
        partner_wait = max(cfg.spectrum_partner_wait, cfg.spectrum_ready_timeout)
        while True:
            # A member an operator holds now will not come (docs/console.md),
            # nor one whose observation of this spectrum has ended.
            held = self._held() - set(session.ready)
            gone = {t for t in session.expected if self._partner_left(session.id, t)}
            pending = session.expected - set(session.ready) - set(session.dropped) - held - gone
            # Another enclosure's telescopes announced on the session board
            # and not ready yet count as members still preparing.
            pending |= await self._board_pending(session)
            # Past the ready timeout, wait on only for members still
            # preparing it (spectrum_partner_wait).
            waited = time.monotonic() - t0
            if waited >= cfg.spectrum_ready_timeout:
                pending = {
                    t
                    for t in pending
                    if t.startswith("board:") or self._partner_preparing(session.id, t)
                }
                remaining = partner_wait - waited
            else:
                remaining = cfg.spectrum_ready_timeout - waited
            if not pending or remaining <= 0:
                break
            await _wait_any([session.tick], min(remaining, cfg.spectrum_check_interval))
        for t in sorted(session.expected & (self._held() - set(session.ready))):
            session.expected.discard(t)
            self._event("spectrum_member_held", gen=state.gen, telescope=t, spectrum=session.id)
        missing = sorted(session.expected - set(session.ready) - set(session.dropped))
        if missing:
            self._event(
                "spectrum_feed_timeout",
                gen=state.gen,
                telescope=unit.name,
                spectrum=session.id,
                missing=missing,
                level="warning",
            )
        if not session.active():
            raise SpectrumFailed(f"{session.id}: no telescope of the feed is guiding")
        try:
            async with asyncio.timeout(cfg.spectrum_ready_timeout):
                await self._spec_lock.acquire()
        except TimeoutError as exc:
            raise SpectrographBusy("the spectrograph is busy with another job") from exc
        try:
            for i in range(obs.count):
                policy = unit.preempt_policy
                if i > 0 and policy in ("now-after-readout", "now"):
                    self._record_preemption(state, unit, policy, aborted=False)
                    raise Preempted(policy)
                taken.append(await self._spectrum_frame(state, unit, obs, session, i))
        finally:
            self._spec_lock.release()

    async def _spectrum_frame(
        self, state: _Generation, unit: TelescopeUnit, obs: Observation, session: _Spectrum, i: int
    ) -> SpectrumFrame:
        cfg = self.config
        spec = obs.spectrum
        assert spec is not None and state.spectrograph is not None
        name = _spec_object(obs.object or obs.name)
        # Each telescope's state as the exposure starts, for the raw frame's
        # header (kiwispec_header: the service never talks to a telescope).
        # Read first: a telescope may drop out of the feed while it is read
        # (an operator park, a fault), and the feed is fixed after it.
        await self._wait_for_guiding(session)
        header = await self._spectrum_header(session, session.active(), name)
        feeding = session.active()
        if not feeding:
            raise SpectrumFailed(f"{session.id}: every telescope of the feed dropped out")
        snaps = header["telescopes"]
        for t in session.dropped:
            snaps[self._spec_name(t)] = {"guide_state": "dropped"}
        frame: dict[str, Any] = {
            "kind": "science",
            "exptime": obs.exptime,
            "object": name,
            "telescopes": [self._spec_name(t) for t in feeding],
        }
        # The target's catalogue astrometry, per feeding telescope, for the
        # header's TARGRAn/TARGDECn/PMRAn... (kiwispec_service, "The header").
        astrometry = _spec_astrometry(spec.get("target"), obs)
        if astrometry:
            frame["targets"] = {self._spec_name(t): dict(astrometry) for t in feeding}
        # The instrument's own parameters, as it takes them (kinds.Spectrum).
        frame.update(spec.get("params") or {})
        asked = self.clock()
        night = self._night_name(asked)
        if night is not None:
            frame["night"] = night
        frame["header"] = header
        if session.board is not None:
            frame["session"] = session.board
        session.started = True
        exposing = [self.units[t] for t in feeding]
        for u in exposing:
            u.exposing = True
        session.pulse()
        try:
            try:
                job = await self._expose_while_fed(state, session, frame)
            except SpectrographBusy as exc:
                raise SpectrographBusy(str(exc)) from exc
            except SpectrographError as exc:
                raise SpectrographFault(f"expose: {exc}") from exc
            job_id = int(job["id"])
            self._spec_job, self._spec_job_owner = job_id, unit.name
            self._event(
                "spectrum_started",
                gen=state.gen,
                telescope=unit.name,
                spectrum=session.id,
                index=i,
                job=job_id,
                telescopes=feeding,
                exptime=obs.exptime,
            )
            view = await self._wait_spectrograph_job(
                state, unit, job_id, obs.exptime + cfg.spectrum_margin, session
            )
        finally:
            for u in exposing:
                u.exposing = False
            session.pulse()
        self._spectrograph_ok()
        result = (view.get("results") or [{}])[-1]
        end = session.active()
        stats = await self._guide_stats(feeding)
        record = self._spectrum_record(state, unit, obs, session, result, feeding, end, stats)
        record["night"] = night
        record["sequencer_utc"] = asked.isoformat()
        path = self._write_spectrum(record)
        self.frames.append(
            {
                "gen": state.gen,
                "telescope": unit.name,
                "index": i,
                "target": obs.name,
                "t": time.monotonic(),
                "spectrum": result.get("file"),
            }
        )
        self._event(
            "spectrum_done",
            gen=state.gen,
            telescope=unit.name,
            spectrum=session.id,
            index=i,
            file=result.get("file"),
            sidecar=path,
            telescopes=feeding,
            telescopes_end=end,
            dropped=dict(session.dropped),
            ended_by=result.get("ended_by"),
            flux_midpoint_utc=result.get("flux_midpoint_utc"),
        )
        if session.feed_lost_kept:
            # Kept on disk (and in the sidecar), but not a spectrum the
            # request asked for: the observation fails.
            raise SpectrumFailed(
                f"{session.id}: every telescope of the feed dropped out; the exposure was"
                f" stopped and kept: {result.get('file')}"
            )
        return SpectrumFrame(str(result.get("file")), path, record)

    async def _expose_while_fed(
        self, state: _Generation, session: _Spectrum, frame: dict[str, Any]
    ) -> dict[str, Any]:
        """The expose request, withdrawn if every telescope of the feed drops
        out while it waits in the spectrograph's queue (behind the other
        enclosure's exposure, up to ``spectrograph_queue_wait``). Before,
        it waited on with nobody feeding it: Aqawan 1 sat idle 22 min behind
        T4's 1800 s spectrum, then started a 1800 s job only to abort it
        (onsky 2026-12-11). Cancelling the request closes its connection;
        the spectrograph service then drops it from the queue."""
        assert state.spectrograph is not None
        req = asyncio.ensure_future(state.spectrograph.expose(**frame))
        try:
            while not req.done():
                if not session.guided():
                    req.cancel()
                    await asyncio.gather(req, return_exceptions=True)
                    if req.cancelled():
                        raise SpectrumFailed(
                            f"{session.id}: every telescope of the feed dropped out"
                            " while waiting for the spectrograph"
                        )
                    break  # it started just then: the job's wait aborts it
                tick = asyncio.ensure_future(session.tick.wait())
                try:
                    await asyncio.wait(
                        [req, tick],
                        timeout=self.config.spectrum_check_interval,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    tick.cancel()
            return req.result()
        finally:
            if not req.done():  # we were cancelled: withdraw it too
                req.cancel()
                await asyncio.gather(req, return_exceptions=True)

    async def _wait_spectrograph_job(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        job_id: int,
        bound: float,
        session: _Spectrum | None = None,
    ) -> dict[str, Any]:
        """Wait (bounded) for a spectrograph job; abort it if every
        telescope feeding it drops out, or if it overruns ``bound``."""
        cfg = self.config
        assert self.spectrograph is not None
        t0 = time.monotonic()
        stopped_at: float | None = None  # feed lost: the exposure was stopped (kept)
        while True:
            try:
                view = await self.spectrograph.job(job_id, wait=cfg.spectrum_poll)
            except SpectrographError as exc:
                if time.monotonic() - t0 <= bound:
                    log.warning("%s: spectrograph job %d: %s", self.name, job_id, exc)
                    await asyncio.sleep(cfg.poll_interval)
                    continue
                report = CleanupReport(state.gen, [unit.name])
                await self._abort_spectrograph(f"not answering: {exc}", report)
                raise SpectrographFault(f"job {job_id}: {exc}") from exc
            if view.get("state") in ("done", "failed", "aborted"):
                break
            why = None
            elapsed = time.monotonic() - t0
            if session is not None and not session.guided() and stopped_at is None:
                if await self._stop_spectrum(state, unit, job_id, session, elapsed):
                    stopped_at = time.monotonic()
                    continue
                why = "every telescope of the feed dropped out"
            elif stopped_at is not None and time.monotonic() - stopped_at > cfg.spectrum_margin:
                why = "every telescope of the feed dropped out; the stopped exposure did not end"
            elif elapsed > bound:
                why = f"not finished within {bound:.0f} s"
            if why is not None:
                report = CleanupReport(state.gen, [unit.name])
                await self._abort_spectrograph(why, report)
                if session is not None and not session.guided():
                    raise SpectrumFailed(f"{session.id}: {why}")
                raise SpectrographFault(f"job {job_id}: {why}")
        self._spec_job = self._spec_job_owner = None
        if view.get("state") == "aborted" and session is not None and not session.guided():
            raise SpectrumFailed(f"{session.id}: every telescope of the feed dropped out")
        if view.get("state") != "done":
            raise SpectrographFault(f"job {job_id} {view.get('state')}: {view.get('error')}")
        return view

    async def _stop_spectrum(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        job_id: int,
        session: _Spectrum,
        elapsed: float,
    ) -> bool:
        """Every telescope dropped out ``elapsed`` s into the exposure: stop
        it, keeping the frame, if it has exposed ``spectrum_keep_after`` and
        the spectrograph can (True); else the caller aborts it."""
        keep = self.config.spectrum_keep_after
        stop = getattr(self.spectrograph, "stop", None)
        if keep is None or elapsed < keep or stop is None:
            return False
        try:
            await stop()
        except Exception as exc:
            log.error("%s: spectrograph stop failed (%r): aborting instead", self.name, exc)
            return False
        session.feed_lost_kept = True
        self._event(
            "spectrum_feed_lost_stop",
            gen=state.gen,
            telescope=unit.name,
            spectrum=session.id,
            job=job_id,
            exposed=round(elapsed, 1),
            dropped=dict(session.dropped),
            level="warning",
        )
        return True

    async def _spectrum_header(
        self, session: _Spectrum, feeding: list[str], name: str
    ) -> dict[str, Any]:
        """The expose request's ``header`` (:mod:`robofast.devices.
        kiwispec_header`): per feeding telescope, the target's name, its
        guider's state and fiber position, the mount, focuser, rotator and
        OTA, and its optics, read now (read only; bounded by
        ``spectrum_header_timeout``; what fails is left out and the header
        says ``UNKNOWN``). The caller marks the members that dropped out
        (FAUSTAT FAILED). Never raises."""
        out: dict[str, dict[str, Any]] = {}

        async def one(t: str) -> None:
            snap: dict[str, Any] = {"object": name}
            out[self._spec_name(t)] = snap
            try:
                async with asyncio.timeout(self.config.spectrum_header_timeout):
                    await self._header_snapshot(t, session.grants.get(t), snap)
            except Exception as exc:
                log.warning("%s: %s: header snapshot incomplete (%r)", self.name, t, exc)

        await asyncio.gather(*(one(t) for t in feeding))
        return {"telescopes": out}

    async def _header_snapshot(self, t: str, tel: Any, snap: dict[str, Any]) -> None:
        """Fill ``snap`` for telescope ``t`` (:meth:`_spectrum_header`)."""
        from robofast.fits_writer import Optics, mount_to_icrs

        if self.imaging is not None:
            optics = Optics.from_dict(self.imaging.config.telescopes.get(t))
            for key in ("aperture", "area", "focal_length"):
                if getattr(optics, key) is not None:
                    snap[key] = float(getattr(optics, key))
        status = getattr(self.units[t].guider, "status", None)
        if status is not None:
            try:
                st = await status()
                snap["guide_state"] = str(st.get("state"))
                # The fiber pixel itself (XFIBER), not the setpoint: the
                # setpoint is it plus fiber_offset (XFIBOFF, YFIBOFF).
                fib = st.get("fiber_nominal") or st.get("fiber") or st.get("target")
                if isinstance(fib, list | tuple) and len(fib) == 2:
                    snap["fiber_x"], snap["fiber_y"] = float(fib[0]), float(fib[1])
                off = st.get("fiber_offset")
                if isinstance(off, list | tuple) and len(off) == 2:
                    snap["fiber_dx"], snap["fiber_dy"] = float(off[0]), float(off[1])
                ff = st.get("fiber_focus")
                if isinstance(ff, dict) and ff.get("fiber_focus_offset_mm") is not None:
                    snap["defocus_mm"] = float(ff["fiber_focus_offset_mm"])
                    snap["fiber_focus_offset"] = float(ff["fiber_focus_offset"])
            except Exception as exc:
                log.warning("%s: %s guider status for the header: %r", self.name, t, exc)
        if tel is None:
            return

        async def get(member: str) -> Any:
            try:
                return await tel.get(member)
            except (GrantRevoked, asyncio.CancelledError):
                raise
            except Exception:
                return None

        for member, key in (("Altitude", "alt"), ("Azimuth", "az"), ("SiderealTime", "lst")):
            v = await get(member)
            if isinstance(v, int | float) and not isinstance(v, bool):
                snap[key] = float(v)
        details = await self._pwi_status(t, tel)
        pwi = details.get("pwi") or {}
        if pwi.get("ra2000_hours") is not None and pwi.get("dec2000_deg") is not None:
            snap["ra_j2000"] = (float(pwi["ra2000_hours"]) * 15.0) % 360.0
            snap["dec_j2000"] = float(pwi["dec2000_deg"])
        else:
            ra, dec = await get("RightAscension"), await get("Declination")
            if isinstance(ra, int | float) and isinstance(dec, int | float):
                eqsys = await get("EquatorialSystem")
                site = getattr(self.imaging, "site", None)
                args = (float(ra), float(dec), eqsys, self.clock(), site)
                if eqsys == 1 and site is not None:  # apparent: astropy, off the loop
                    r_deg, d_deg, _, _ = await asyncio.to_thread(mount_to_icrs, *args)
                else:
                    r_deg, d_deg, _, _ = mount_to_icrs(*args)
                snap["ra_j2000"], snap["dec_j2000"] = r_deg, d_deg
        for src, key in (
            ("focuser_position", "focuser"),
            ("rotator_mech_deg", "rotator_mech"),
            ("m3_port", "port"),
            ("pointing_model", "pointing_model"),
        ):
            if pwi.get(src) not in (None, 0, ""):
                snap[key] = pwi[src]
        ota = details.get("ota") or {}
        for key in ("m1_temp", "m2_temp", "m3_temp", "ambient_temp", "backplate_temp", "fans_on"):
            if ota.get(key) is not None:
                snap[key] = ota[key]
        for grant, _, kind in getattr(self.imaging, "_aux", {}).get(t, []):
            for member, key in (
                (("Position", "focuser"),)
                if kind == "focuser"
                else (("Position", "rotator_position"), ("MechanicalPosition", "rotator_mech"))
            ):
                try:
                    v = await grant.get(member)
                except (GrantRevoked, asyncio.CancelledError):
                    raise
                except Exception:
                    continue
                if isinstance(v, int | float) and not isinstance(v, bool):
                    snap.setdefault(key, float(v))

    async def _pwi_status(
        self, t: str, tel: Any, *, timeout: float | None = None, quiet: bool = False
    ) -> dict[str, Any]:
        """robofast's PWI server's ``Action("Status")`` (read only), when the
        telescope offers it (``SupportedActions``, asked once); {} otherwise.
        ``quiet``: a failed read raises instead of being logged and
        answered with {} (the periodic publisher logs, rate-limited)."""
        if t not in self._status_action:
            try:
                actions = await tel.get("SupportedActions", timeout=timeout)
                self._status_action[t] = isinstance(actions, list) and "Status" in actions
            except (GrantRevoked, asyncio.CancelledError):
                raise
            except Exception:
                if quiet:
                    raise
                return {}
        if not self._status_action[t]:
            return {}
        try:
            text = await tel.call("Action", "Status", "", timeout=timeout)
            out = json.loads(text) if isinstance(text, str) else text
            return out if isinstance(out, dict) else {}
        except (GrantRevoked, asyncio.CancelledError):
            raise
        except Exception as exc:
            if quiet:
                raise
            log.warning("%s: %s PWI status for the header: %r", self.name, t, exc)
            return {}

    # -- telemetry between events (module doc) ------------------------------------

    async def publish_pwi_status(self) -> None:
        """Every ``pwi_status_interval``, each telescope's PWI status into
        the registry (module doc, "Telemetry between events"). Runs until
        cancelled; returns at once when the interval is 0."""
        interval = self.config.pwi_status_interval
        if not interval or interval <= 0:
            return
        failed_at: dict[str, float] = {}

        async def one(name: str, unit: TelescopeUnit) -> None:
            # Passive: a failed read never drops the driver or reconnects.
            grant = unit.telescope.grant(f"{self.name}/telemetry/{name}", passive=True)
            delay = interval
            while True:
                outcome = await self._pwi_publish_once(name, grant, failed_at)
                delay = pwi_backoff(delay, outcome, interval)
                await asyncio.sleep(delay)

        await asyncio.gather(*(one(name, unit) for name, unit in self.units.items()))

    async def _pwi_publish_once(self, t: str, grant: Grant, failed_at: dict[str, float]) -> str:
        """One telescope's read and publish (never raises but for a
        cancellation): ``"ok"``, ``"skipped"`` (owner busy, not connected,
        no Status action) or ``"failed"`` (logged at most once a minute)."""
        unit = self.units[t]
        if unit.telescope.busy:
            return "skipped"  # an observing command first; the next round reads
        if not unit.telescope.connected:
            return "skipped"  # never connect for telemetry: the observing task does
        cfg = self.config
        try:
            async with asyncio.timeout(cfg.pwi_status_timeout + 1.0):
                report = await self._pwi_status(
                    t, grant, timeout=cfg.pwi_status_timeout, quiet=True
                )
        except asyncio.CancelledError:
            raise
        except NotConnectedYet:
            return "skipped"
        except Exception as exc:
            now = time.monotonic()
            if now - failed_at.get(t, -1e9) >= 60.0:
                failed_at[t] = now
                log.warning("%s: %s: PWI status for telemetry: %r", self.name, t, exc)
            return "failed"
        if not report:
            return "skipped"
        self._publish_pwi_report(t, report)
        return "ok"

    def _publish_pwi_report(self, t: str, report: dict[str, Any]) -> None:
        """The PWI server's status report (:meth:`PWIMount.report
        <robofast.devices.pwi_server.PWIMount.report>`) as registry values:
        the names and FITS keywords the frame pipeline uses where it
        publishes the same quantity (robofast.imaging)."""
        age = 3 * self.config.pwi_status_interval

        def num(v: Any) -> float | None:
            if isinstance(v, bool) or not isinstance(v, int | float):
                return None
            return float(v) if math.isfinite(v) else None

        def put(name: str, value: Any, unit: str = "", kw: str | None = None, c: str = "") -> None:
            if value is not None:
                self.registry.publish(
                    f"{t}.{name}", value, max_age=age, unit=unit, keyword=kw, comment=c
                )

        pwi = report.get("pwi") if isinstance(report.get("pwi"), dict) else {}
        if pwi.get("connected") is not False:
            # (PWI not connected to the mount: its position is not one.)
            put("tel.alt", num(pwi.get("alt_deg")), "deg", "ALT", "Altitude at exposure start")
            put("tel.az", num(pwi.get("az_deg")), "deg", "AZ", "Azimuth at exposure start")
            if isinstance(pwi.get("tracking"), bool):
                put("tel.tracking", pwi["tracking"], "", "TRACKING", "Mount tracking")
        # FOCPOS only where the frame pipeline reads a focuser at each light
        # exposure's start anyway: elsewhere a header would gain a position
        # up to an interval old (after an autofocus, the wrong one).
        aux = {kind for _, _, kind in getattr(self.imaging, "_aux", {}).get(t, [])}
        put(
            "focuser.position",
            num(pwi.get("focuser_position")),
            "um",
            "FOCPOS" if "focuser" in aux else None,
            "Focuser position",
        )
        # Not rotator.mechanical: the PA calibration reads that name, and
        # a telescope without a rotator device has it calibrated at 0.
        put(
            "rotator.pwi_mechanical", num(pwi.get("rotator_mech_deg")), "deg", c="PWI rotator angle"
        )
        rms = report.get("rms_error_arcsec")
        if isinstance(rms, dict):
            for axis, name in (("alt", "alt"), ("az", "azm")):
                put(
                    f"mount.{name}_rms_error_arcsec",
                    num(rms.get(axis)),
                    "arcsec",
                    c=f"PWI2 {axis} encoder RMS error",
                )
        ota = report.get("ota")
        if isinstance(ota, dict):
            for key, value in ota.items():
                if key == "fans_on":
                    put("ota.fans_on", value if isinstance(value, bool) else None, c="OTA fans on")
                else:
                    put(f"ota.{key}", num(value), "C", c=f"OTA {key.replace('_', ' ')}")

    async def _guide_stats(self, telescopes: list[str]) -> dict[str, Any]:
        """Each feeding telescope's guide telemetry now (residual rms, flux,
        ...), from its guider's status; failures are recorded, not raised."""
        out: dict[str, Any] = {}

        async def one(name: str) -> None:
            status = getattr(self.units[name].guider, "status", None)
            if status is None:
                out[name] = {"error": "guider has no status"}
                return
            try:
                st = await asyncio.wait_for(status(), 10.0)
            except Exception as exc:
                out[name] = {"error": repr(exc)}
                return
            out[name] = {
                "state": st.get("state"),
                "target": st.get("target"),
                "fiber_nominal": st.get("fiber_nominal"),
                "fiber_offset": st.get("fiber_offset"),
                "fiber_focus": st.get("fiber_focus"),
                "reacquisitions": st.get("reacquisitions"),
                "telemetry": st.get("telemetry") or {},
            }

        await asyncio.gather(*(one(t) for t in telescopes))
        return out

    def _spectrum_record(
        self,
        state: _Generation,
        unit: TelescopeUnit,
        obs: Observation,
        session: _Spectrum,
        result: dict[str, Any],
        feeding: list[str],
        end: list[str],
        stats: dict[str, Any],
    ) -> dict[str, Any]:
        spec = obs.spectrum or {}
        record: dict[str, Any] = {
            "version": 1,
            "kind": "science",
            # A test frame (rehearsal / dry run): not data (docs/data.md).
            **({"test": True} if result.get("test") else {}),
            "file": result.get("file"),
            "object": obs.object or obs.name,
            "observation": obs.name,
            "spectrum": session.id,
            "sequencer": self.name,
            "generation": state.gen,
            "leader": session.leader,
            "ids": self._ids(unit.name),
            "feed_requested": list(spec.get("feed") or []),
            "telescopes": feeding,
            "telescopes_spectrograph": [self._spec_name(t) for t in feeding],
            "telescopes_end": end,
            "dropped": dict(session.dropped),
            "feed_lost_kept": session.feed_lost_kept,
            "guide_restarts": dict(session.guide_restarts),
            "guide": stats,
            "acquisition": {t: self.units[t].acquisition for t in feeding if t in self.units},
            "exptime": result.get("exptime"),
            "exptime_requested": result.get("exptime_requested", obs.exptime),
            "ended_by": result.get("ended_by"),
            "start_utc": result.get("start_utc"),
            "expmeter_counts": result.get("expmeter_counts"),
            "target_counts": result.get("target_counts"),
            "flux_midpoint_s": result.get("flux_midpoint_s"),
            "flux_midpoint_utc": result.get("flux_midpoint_utc"),
            "flux_midpoint_jd": result.get("flux_midpoint_jd"),
            **self._record_extra(result),
            "target": spec.get("target")
            or {"name": obs.object or obs.name, "ra_hours": obs.ra_hours, "dec_deg": obs.dec_deg},
            "spectrograph": result,
            "warnings": list(result.get("warnings") or []),
        }
        if self.spectra is not None:
            site = self.spectra.site
            record["site"] = {
                "name": self.spectra.site_name,
                "latitude": site.latitude,
                "longitude": site.longitude,
                "elevation": site.elevation,
            }
            record["barycentric"] = self.spectra.correct(record)
        return record

    def _record_extra(self, result: dict[str, Any]) -> dict[str, Any]:
        """The spectrograph's ``record_keys`` of a frame's result (SpectrographHook)."""
        keys = getattr(self.spectrograph, "record_keys", ())
        return {k: result.get(k) for k in keys}

    def _write_spectrum(self, record: dict[str, Any]) -> str | None:
        self.spectrum_records.append(record)
        if self.spectra is None:
            return None
        try:
            return str(self.spectra.write(record))
        except OSError as exc:
            # The raw frame is safe on the spectrograph PC; only robofast's
            # metadata is lost. Loud, but not a reason to stop observing.
            log.exception("%s: spectrum sidecar for %s", self.name, record.get("file"))
            self._event(
                "spectrum_sidecar_failed",
                file=record.get("file"),
                error=repr(exc),
                level="critical",
            )
            return None

    async def _spectrograph_calibration(
        self, state: _Generation, unit: TelescopeUnit, obs: Observation, taken: list[Any]
    ) -> None:
        """The spectrograph's calibration frames (``obs.calibration``) as one
        job; the telescope does nothing. Bounded by the frames' exposure
        times plus ``spectrum_margin`` per frame."""
        if state.spectrograph is None:
            raise Unsupported(f"{unit.name}: no spectrograph for {obs.name}")
        frames = [dict(f) for f in obs.calibration or []]
        n = sum(int(f.get("n", 1)) for f in frames)
        bound = sum(float(f.get("exptime", 0.0)) * int(f.get("n", 1)) for f in frames)
        bound += n * self.config.spectrum_margin
        try:
            async with asyncio.timeout(self.config.spectrum_ready_timeout):
                await self._spec_lock.acquire()
        except TimeoutError as exc:
            raise SpectrographBusy("the spectrograph is busy with another job") from exc
        unit.exposing = True
        night = self._night_name(self.clock())
        try:
            try:
                job = await state.spectrograph.calibrate(frames, night=night)
            except SpectrographBusy as exc:
                raise SpectrographBusy(str(exc)) from exc
            except SpectrographError as exc:
                raise SpectrographFault(f"calibrate: {exc}") from exc
            job_id = int(job["id"])
            self._spec_job, self._spec_job_owner = job_id, unit.name
            self._event(
                "spectrograph_calibration_started",
                gen=state.gen,
                telescope=unit.name,
                job=job_id,
                frames=frames,
            )
            view = await self._wait_spectrograph_job(state, unit, job_id, bound)
        finally:
            unit.exposing = False
            self._spec_lock.release()
        self._spectrograph_ok()
        for result in view.get("results") or []:
            record = {
                "version": 1,
                "kind": result.get("kind"),
                # A test frame (rehearsal / dry run): not data (docs/data.md).
                **({"test": True} if result.get("test") else {}),
                "file": result.get("file"),
                "object": result.get("object"),
                "observation": obs.name,
                "sequencer": self.name,
                "generation": state.gen,
                "dark": result.get("dark"),
                "exptime": result.get("exptime"),
                "start_utc": result.get("start_utc"),
                "night": night,
                **self._record_extra(result),
                "spectrograph": result,
                "warnings": list(result.get("warnings") or []),
            }
            path = self._write_spectrum(record)
            taken.append(SpectrumFrame(str(result.get("file")), path, record))
        self._event(
            "spectrograph_calibration_done",
            gen=state.gen,
            telescope=unit.name,
            job=job_id,
            files=[f.file for f in taken],
        )

    async def _abort_spectrograph(self, reason: str, report: CleanupReport) -> None:
        """Abort this sequencer's spectrograph job, if one is running
        (bounded by the hook's own timeout; never raises)."""
        if self.spectrograph is None or self._spec_job is None:
            return
        job = self._spec_job
        self._event("spectrograph_abort", gen=report.generation, job=job, reason=reason)
        ended = await self.spectrograph.abort(reason)
        report.spectrograph_aborted = ended
        self._event("spectrograph_aborted", gen=report.generation, job=job, ended=ended)
        if ended:
            if self._spec_job == job:
                self._spec_job = self._spec_job_owner = None
        else:
            report.errors.append(f"spectrograph: job {job} did not confirm the abort")

    async def _startup_spectrograph(self, report: CleanupReport) -> None:
        """At startup: abort a spectrum a crashed predecessor left running
        (a job whose telescopes are ours)."""
        if self.spectrograph is None:
            return
        try:
            st = await asyncio.wait_for(self.spectrograph.status(), 15.0)
        except Exception as exc:
            report.errors.append(f"spectrograph status: {exc!r}")
            return
        job = st.get("job") or {}
        if job.get("state") not in ("queued", "running"):
            return
        ours = {self._spec_name(t) for t in self.units}
        theirs = {t for f in job.get("frames") or [] for t in f.get("telescopes") or []}
        client = getattr(self.spectrograph, "client", None)
        if job.get("client") and client and job.get("client") != client:
            # Another enclosure's shared spectrum that our telescopes fed
            # (docs/kiwispec.md, "Shared sessions"): not ours to abort.
            return
        if theirs & ours:
            self._spec_job, self._spec_job_owner = int(job["id"]), None
            await self._abort_spectrograph("startup: left running by a predecessor", report)

    # -- cleanup ----------------------------------------------------------

    async def _cleanup(self, gen: int, what: str = "cleanup") -> CleanupReport:
        """Abort every exposure and park every telescope, in parallel."""
        report = CleanupReport(gen, list(self.units))
        t0 = time.monotonic()
        self._event(f"{what}_start", gen=gen)
        holder = f"{self.name}/cleanup#{gen}"
        grants = {
            u.name: (u.telescope.grant(holder), u.camera.grant(holder)) for u in self.units.values()
        }
        # The spectrograph first (bounded), alongside the cameras and the
        # guiders: nothing may still be exposing when the telescopes park.
        if what == "startup_cleanup":
            spec = asyncio.create_task(self._startup_spectrograph(report))
        else:
            spec = asyncio.create_task(self._abort_spectrograph(f"cleanup #{gen}", report))
        try:
            await asyncio.gather(
                *(
                    self._cleanup_unit(name, tel, cam, report, spec)
                    for name, (tel, cam) in grants.items()
                )
            )
            await asyncio.wait({spec}, timeout=self.config.spectrograph_abort_wait)
        finally:
            if not spec.done():
                report.errors.append("spectrograph: abort still running after the cleanup")
                self._orphans.add(spec)
                spec.add_done_callback(self._orphans.discard)
            for pair in grants.values():
                for g in pair:
                    g.revoke("cleanup done")
        report.duration = time.monotonic() - t0
        for unit in self.units.values():
            if unit.park_requested is not None and unit.name in report.parked:
                unit.park_requested = None  # parked by the cleanup
        self._event(
            f"{what}_done",
            gen=gen,
            aborted=report.aborted,
            parked=report.parked,
            errors=report.errors,
            duration=report.duration,
            spectrograph_aborted=report.spectrograph_aborted,
            lamps_off=report.lamps_off,
        )
        for err in report.errors:
            log.error("%s cleanup #%d: %s", self.name, gen, err)
        return report

    async def _cleanup_unit(
        self,
        name: str,
        tel: Grant,
        cam: Grant,
        report: CleanupReport,
        spectrograph: asyncio.Task | None = None,
    ) -> None:
        """Abort the exposure, stop the guider and any slew, and switch its
        lamps off (in parallel), then -- once the spectrograph's abort has ended, or after
        ``spectrograph_abort_wait`` -- park. Every step is bounded."""
        await self._make_ready(name, tel, cam, report)
        if spectrograph is not None and not spectrograph.done():
            await asyncio.wait({spectrograph}, timeout=self.config.spectrograph_abort_wait)
        await self._park(name, tel, report)

    async def _make_ready(self, name: str, tel: Grant, cam: Grant, report: CleanupReport) -> None:
        """Everything of the cleanup but the park, in parallel and bounded:
        abort the exposure, stop the guider and any slew, lamps and ADC
        off, tracking rates back to 0."""
        await asyncio.gather(
            self._cleanup_camera(name, cam, report),
            self._stop_guider(name, report),
            self._abort_slew(name, tel, report),
            self._cleanup_sequences(name, report),
            self._cleanup_adc(name, report),
            self._cleanup_rates(name, tel, report),
        )

    async def _cleanup_rates(self, name: str, tel: Grant, report: CleanupReport) -> None:
        """A moving target's tracking rates back to 0 before the park (bounded;
        if it fails they stay marked set, and the next slew resets them first)."""
        unit = self.units.get(name)
        if unit is None or not unit.follow_rates:
            return
        try:
            async with asyncio.timeout(10.0):
                await tel.set("RightAscensionRate", 0.0)
                await tel.set("DeclinationRate", 0.0)
            unit.follow_rates = False
            self._event("follow_rates_reset", gen=report.generation, telescope=name)
        except (DeviceError, TimeoutError) as exc:
            report.errors.append(f"{name}: tracking rates reset: {exc!r}")

    async def _stop_guider(self, name: str, report: CleanupReport) -> None:
        unit = self.units.get(name)
        if unit is None or unit.guider is None:
            return
        # The guide loop moves the mount: stop it before parking.
        if not await unit.guider.stop("cleanup"):
            report.errors.append(f"{name}: guider did not confirm stop")
        self._event("guiding_stopped", gen=report.generation, telescope=name, why="cleanup")

    async def _cleanup_camera(self, name: str, cam: Grant, report: CleanupReport) -> None:
        unit = self.units.get(name)
        disabled = unit is not None and unit.camera_disabled is not None
        try:
            state = await cam.get("CameraState")
        except DeviceError as exc:
            if disabled:
                # Disabled for the night (module doc): nothing has been started
                # on it since, and its silence is no error of the telescope's
                # (MINERVA dry run 2026-11-29).
                self._event(
                    "cleanup_camera_disabled",
                    gen=report.generation,
                    telescope=name,
                    error=str(exc)[:200],
                )
                return
            report.errors.append(f"{name}: camera state: {exc}")
            state = None  # unknown: abort anyway
        if state == CAMERA_IDLE:
            return
        member = "AbortExposure" if self.config.abort_policy == "abort" else "StopExposure"
        try:
            await cam.call(member)
            report.aborted.append(name)
        except DeviceError as exc:
            report.errors.append(f"{name}: camera {member}: {exc}")

    async def _abort_slew(self, name: str, tel: Grant, report: CleanupReport) -> None:
        try:
            if await tel.get("Slewing"):
                await tel.call("AbortSlew")
        except DeviceError as exc:
            report.errors.append(f"{name}: telescope abort slew: {exc}")

    async def _park(self, name: str, tel: Grant, report: CleanupReport) -> None:
        cfg = self.config
        try:
            if not await tel.get("AtPark"):
                await tel.call("Park", timeout=cfg.park_timeout)
                await self._wait_for(
                    lambda: tel.get("AtPark"), bool, cfg.park_timeout, what=_member(tel, "AtPark")
                )
            report.parked.append(name)
        except (DeviceError, TimeoutError) as exc:
            report.errors.append(f"{name}: telescope park: {exc!r}")


def _spec_object(name: str) -> str:
    """The target's name as the spectrograph service takes it: verbatim
    (its header's ``OBJECTn``; the service makes the raw file's name safe
    itself), less quotes and control characters, at most 68 characters."""
    return re.sub(r"[\x00-\x1f\x7f']", "", name).strip()[:68] or "object"


def _spec_astrometry(target: Any, obs: Observation) -> dict[str, float]:
    """A spectrum target's catalogue astrometry as the spectrograph service
    takes it (``targets``: ``ra``/``dec`` degrees, ``pm_ra``/``pm_dec``
    mas/yr, ``epoch`` Julian year, ``parallax`` mas, ``rv`` km/s), from the
    plan's ``spectrum["target"]`` (:meth:`robofast.request_model.Target.
    internal`), else the observation's own coordinates. The epoch defaults
    to 2000.0, as the request model's does; an unknown value is left out."""
    t = target if isinstance(target, dict) else {}
    out: dict[str, float] = {}

    def put(key: str, value: Any) -> None:
        if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
            out[key] = float(value)

    put("ra", t.get("ra_hours", obs.ra_hours))
    if "ra" in out:
        out["ra"] = (out["ra"] * 15.0) % 360.0
    put("dec", t.get("dec_deg", obs.dec_deg))
    for key in ("pm_ra", "pm_dec", "epoch", "parallax", "rv"):
        put(key, t.get(key))
    if "ra" in out and "dec" in out:
        out.setdefault("epoch", 2000.0)
    return out


def _accepts_files(report: Callable[..., Any]) -> bool:
    """Whether a plan's ``report`` takes the ``files`` keyword."""
    try:
        params = inspect.signature(report).parameters
    except (TypeError, ValueError):
        return False
    return "files" in params or any(p.kind is p.VAR_KEYWORD for p in params.values())


async def _wait_any(events: Sequence[asyncio.Event], timeout: float) -> None:
    """Wait until any of ``events`` is set, or for ``timeout`` seconds."""
    if any(e.is_set() for e in events):
        return
    waiters = [asyncio.ensure_future(e.wait()) for e in events]
    try:
        await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waiters:
            w.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)


async def _no_exposures(exptime: float) -> np.ndarray:
    raise RuntimeError("no exposures here")
