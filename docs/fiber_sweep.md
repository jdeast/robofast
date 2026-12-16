# Fiber-focus and fiber-position sweeps, and the fiber hunts

How to measure `autofocus.fiber_focus_offset` and `guide.fiber_offset`
(docs/guider.md, "Fiber offsets") on the sky, one telescope at a time,
with `python -m robofast.sites.minerva.fiber_sweep`.

## What it does

On a telescope that is **already guiding on a bright star in a manual
session**, it steps either the FAU focuser away from the guider's best
focus (`focus`) or the guide setpoint away from the fiber pixel (`xy`),
takes one KiwiSpec spectrum fed by that telescope alone at each point
(default 60 s, object `fibfoc+0600` or `fibxy+050+000`), and appends one
JSON line per point to the log: the time, the offset, the focuser
position or setpoint, the guider's residual rms, flux and FWHM averaged
over the exposure (and whether it guided throughout), the wind and gust,
the frame's file name and its FAU or exposure-meter counts.

The points interleave the zero offset, so every offset has a baseline on
both sides and slow changes of seeing, transparency and wind cancel:

- focus (um at the focuser): `0, +600, 0, +900, 0, +300, 0, +1200, 0`
  (`--offsets-um`; `--um-per-step`, default 1.0 for MINERVA);
- xy (arcsec, through the FAU plate scale from the guider, or
  `--plate-scale`): for each amplitude a of `--xy-arcsec` (default
  `0.5,1.0`), `0, +a x, 0, -a x, 0, +a y, 0, -a y, 0` (17 points). The xy
  sweep is for a calm night.

It always ends back at zero offset (also after an error or Ctrl-C; a
failure to get back is logged as `zero_failed` and must be fixed by hand:
`POST /focus_offset {"offset": 0}` or `POST /fiber_offset {"dx": 0,
"dy": 0}` on the guider).

**Wind gate**: it does not start while the sustained wind is over
`--max-wind` mph (default 20; exit code 3), and pauses before each point
while it is, for up to `--wind-wait` s (default 900), then stops (exit
code 2). The wind is the weather server's ObservingConditions `windspeed`
(and `windgust`, logged); unreadable counts as too windy unless
`--allow-unknown-wind`.

**Guiding lost**: a guider that has given up (`failed`, `stopped`,
`idle`), or is not guiding within `--guide-wait` s (default 120) after a
move, is started again on the same target (`POST /start`, as the
console's `guide_start`; logged `guide_restarted` or
`guide_restart_failed`); a focus sweep restarts at zero focus offset and
then steps back to the point. A point whose spectrum saw the star lost or
reacquired is redone (`point_redo`). Up to `--guide-restarts` (default 3)
restarts and redos per point; restarts that all fail stop the sweep (exit
code 2, at zero), and a point that keeps losing its star is logged as it
is. A `--with-telescope` partner that is not guiding is restarted the
same way (`partner_restarted`), up to `--guide-restarts` tries per point;
if it does not guide, that exposure has no `partner_point`
(`partner_not_guiding`) and it is tried again at the next point. MINERVA
2026-12-15: T4's guider failed on its fourth star loss of the night and
the hunt stopped; JDE: "we shouldn't just give up, we should restart the
acquisition".

What it touches: the guider's `POST /focus_offset`, `POST /fiber_offset`
and, when guiding is lost, `POST /stop` and `POST /start` (the guider
service must run a release that has them), and
the KiwiSpec service's `POST /expose` (through its queue, as client
`fiber_sweep/<telescope>`, waiting up to `--queue-wait` s behind other
clients). It never slews and never takes or releases the manual session.
Whether the spectra are test frames is the KiwiSpec service's
`test_frames` setting. The iodine position is the service's own unless
`--iodine in|out` asks for one (MINERVA's stage is fixed `in`: asking for
`out` fails the frame; 2026-12-16 the old default `out` stopped a hunt).

## Hunting for a lost fiber

When a telescope's light does not reach the spectrograph at all (T4,
2026-12-14), `hunt` searches for its fiber: the guide setpoint visits a
grid of `--step-px` (default 8 FAU px, about 2") around the configured
fiber pixel out to `--radius-px` (default 50, the guider's limit), nearest
first, one spectrum each (object `fibhunt+008-016`). There are no zero
points between: the first point (zero offset) is the baseline. It stops at
the first point with light, logs `found` with `dx_px`, `dy_px`, and goes
back to zero. A full grid at the defaults is 121 points: about 2.5 h at
60 s, so pick the brightest star available and a short `--exptime`.

The light is measured in the **raw frame** (MINERVA's KiwiSpec has no
exposure meter): `--frame-command` is a shell command that writes the
frame named `{file}` to stdout, for example a `cat` of the spectrograph's
data share or an `ssh ... cat` through a host that mounts it; it is tried
`--frame-tries` times, `--frame-wait` s apart, since the frame lands a
little after its job ends. The frame is median-binned 4x4 (cosmic rays and
hot pixels drop out) and the light is the summed excess (ADU) of the bins
more than 3 sigma above the frame's median: `light` as is and
`light_diff` against the first point's frame, logged per point as
`light` rows. A point has light when `light_diff` is over `--found-min`
(default 5e5) and `light` over `--found-factor` (default 3) x the first
point's. On KiwiSpec (2026-12-14) two 5 min darks differ by ~4e4 and a
30 min spectrum of a V~10 star gives ~1.5e6, so a bright star clears
5e5 in seconds.

Other telescopes feeding the spectrograph during the hunt would swamp
the measure. Either keep them off it, or give `--mask-frame`, a bright
recent frame of theirs (fetched with the same command): the bins of their
traces (over 5 % of its 99.9th percentile, grown by one bin) and bins
under `--light-adu` (default 30 ADU per 4x4 bin) are then not counted. On
KiwiSpec the traces repeat every ~19 bins, T2 then T1 4 bins on, so T3's
and T4's fall between them. Checked on n20261213 (mask from a V~3 T1+T2
frame, 38 % of the bins): every T1, T2 and T1+T2 frame of the night left
at most 1.4e5 outside the mask, under `--found-min`. Without
`--frame-command`, the exposure meter's counts are used where a
spectrograph has one (`expmeter_counts`); with neither, the hunt stops at
the first point.

A find is within one step of the fiber (the first partial overlap stops
it): refine it with an `xy` sweep there, then put the offset in the
guider config's `guide.fiber_offset`.

## Finding a fiber anywhere in the field: the Moon's limb

The grid hunt searches a disc of ~50 px around the configured pixel, at
~1 min a point. When the fiber is farther out (T4, 2026-12-15: ~95 % of
the disc within 45 px ruled out, the fiber known to transmit), `limb`
finds it anywhere in the FAU field in ~10-20 short spectra, with the
Moon's bright limb as a moving edge
(`robofast/sites/minerva/fiber_limb.py`):

1. **Place the limb.** The telescope is slewed, through the sequencer's
   manual-control channel (`slew`, through robofast's pointing model), to
   the Moon's topocentric place (astropy) at the expected middle of the
   next spectrum plus an offset that puts the bright limb across the FAU
   field. The mount tracks sidereal, so the Moon drifts ~0.3-0.5"/s
   (1-2 FAU px/s) against it; every step re-slews.
2. **Expose.** One short KiwiSpec spectrum (`--exptime`, default 2 s, at
   most 10), and FAU frames from the guider's `POST /snapshot` before,
   during and just after it (the guider must not be guiding: `/snapshot`
   refuses then). The FAU exposure starts at `--fau-exptime` (0.05 s; the
   FAU is a 2 % pickoff) and is quartered while the lit side saturates,
   doubled while it is faint.
3. **Light.** The light on the telescope's trace (as the hunt measures
   it: `--frame-command`, `--trace-frame`, `--light-adu`). For the log
   only, each step is labelled by the fraction of the way from the darkest
   step seen to the brightest: over `--lit-frac` (0.6) lit, under
   `--dark-frac` (0.25) dark, between a **straddle**; with less than
   `--min-contrast` (1e5 ADU) between them, all lit if over `--lit-min`
   (1.5e5), else dark. The search does not use these labels (see 5).
4. **Where the limb was.** The FAU frame nearest the spectrum's middle,
   sky subtracted, per second (saturated pixels unknown), moved by the
   Moon's drift the ephemeris predicts to the spectrum's middle, averaged
   over the fiber (`--fiber-radius`, 3 px), gives for every FAU pixel the
   Moon's surface brightness a fiber there would have seen: highlands
   and maria included, not just lit or dark. The limb is found in it: the
   sky is what is under 30 % of the way to the lit level and connected to wide patches
   of real sky, the Moon all the rest, so the maria (darker than the half
   level on T4's frames) make no edges and only the outermost lit-to-dark
   transition counts; edge points within 4 bins of the frame's border are
   dropped. A circle of the Moon's radius tonight over the plate scale is
   fitted to them by RANSAC and refined on its inliers (70 % at least); if
   it does not fit it is an `edge` (the terminator), placed by a line.
5. **Where the fiber can be.** For a fiber in a given pixel, each step's
   light should be `A x` the surface brightness there `+ B`: one
   throughput `A` and one trace dark level `B` for the whole hunt, both
   unknown, fitted per pixel. `B` is held near the darkest light, since the
   dark steps pin it, and `A` near the light's range over the lit level.
   The misfit is the sum of the squared residuals, each in units of
   `--light-sigma` (0.15) of the light's range added in quadrature with
   `--light-scatter` (0.2) of the light itself, and each capped at 3 sigma.
   - A step brighter than any before rescales nothing (2026-12-16, T1: a
     lit step 1.5x the earlier ones rescaled every earlier step under the
     old classification, and the misfit went 3 -> 26).
   - A straddle (intermediate light) puts the fiber where the surface is
     that bright, at the edge.
   - One misjudged step does not empty the region.

   The region is the pixels within 4 of the best misfit. The estimate is
   their centroid (weighted by the likelihood) with its scatter, logged
   with the best pixel's `A` and `B` (`fit`).
6. **Halve it.** The next limb is placed through the region so it cuts it
   in half, oriented along the region's longest direction among the limb
   orientations `--angles` (deg from the bright limb's midpoint, default
   -45,-22.5,0,22.5,45: there the crescent is wide enough that the
   terminator stays out of the field). How the sky maps onto the FAU
   (rotation, parity, pointing error) is learnt from the fitted limb
   circles; the first step puts the bright limb's midpoint on the field's
   centre, whatever the rotation. A limb that gives the mapping no sample
   (no fit, or one out of line) still says where it fell: how far along
   the cut's normal from where it was aimed moves the mapping's field
   centre by that much until the next fit (logged as `nudge_px`), so the
   next plan is not the same one. A cut that removes under `--min-shrink`
   (20 %) of the region (`shrink`, logged with `region_px`) is not made
   again at the same orientation.
7. **Stop.** It logs `found` (and a `found_rule` row saying which rule
   fired) after at least `--min-steps` (6), with lit and dark both seen,
   when any of these holds:
   - the estimate's 2-sigma is under `--stop-px` (3 px);
   - a straddle step leaves the region under `--found-straddle-px`
     (40 px);
   - the region has been under `--found-px` (100 px) for 2 steps with the
     misfit flat (within 1), so more steps would add little.

   A region of 300 px leaves the estimate ~5 px off, so these defaults are
   smaller than that.

   Otherwise it stops after `--max-steps` (20; logged as `estimate`, exit code
   4). Exit codes: 0 found, 2 stopped, 3 refused, 4 not converged.
   It stops early after `--max-misses` (4) steps in a row whose FAU frame
   shows no Moon edge (all sky or all Moon), and after `--max-dark-steps`
   (8) with no light on the trace at all. A step with no edge is a failed
   pointing, not a dark constraint: the mapping's latest sample is dropped
   and the next step puts the limb on the field centre at another of
   `--angles`. A limb fit counts for the mapping only if its circle fits
   within `--limb-rms` (8 px), and only if its centre moved from the
   others' as the offsets did, at one scale (0.4-1.3 x the plate scale's,
   within 35 %; the scale measured is logged as `k`: a mount whose moves
   fall short shows there). Each step's FAU frame is saved as
   `<log>_fau/stepNN.npz` (image, origin and binning, time, exposure, the
   fit; `--no-save-frames` not to), for replaying a failure. Interrupted
   (Ctrl-C or SIGTERM), every sweep aborts its spectrum at once, freeing
   the spectrograph, and exits 130.

**The trace mask.** `--trace-frame` is a frame lit through the hunted
fiber alone (T4: a daylight frame). For a telescope that has none, a frame
lit through it and one other fiber serves with `--trace-offset`: the other
fiber's traces lie that many raw rows away (its row minus this one's; in
n20261212.HD177329.0003, T2's at ~953 and T1's at ~968 by column 1000, so
`-15` for T1, `+15` for T2); only trace bins with the partner there are
kept. It refuses to start (exit 3) if the mask keeps under `--min-trace`
(1 %) of the frame. The dry run's fake trace frame has the second fiber
too when `--trace-offset` is given.

The log has, per step, a `limb_step` row (the orientation `psi`, the
offset from the Moon, the slew, the Moon's place and altitude, the
spectrum, the FAU frames' times and exposures, the fitted edge, its kind
and saturation, the light, its class, the sky->FAU mapping) and a
`limb_estimate` row (all the classes, the dark and lit levels, the
estimate). The result is the FAU pixel `x`, `y` (and `dx`, `dy` from the
configured fiber pixel), which goes into the guider config's
`guide.target`, after a refining `xy` sweep on a star there.

**Safety.** It moves only the telescope, only with the sequencer's manual
`slew` (the sequencer checks the manual session, its lease and the open
enclosure), never more than `--max-offset` (2400") from the Moon's
centre. It refuses to start while the guider is guiding, and refuses, or
stops, with the Moon under `--min-moon-alt` (20 deg). It does not touch
the guider's setpoint, focus or window, and ends where it is: `release`
the telescope in the console.

**Counts.** On KiwiSpec (2026-12-14, `--light-adu 5`, T4's daylight trace
frame) a dark T4 trace measures ~6.1e4 +- 2e3, and Markab (V 2.5) gave
~2e6 in 10 s on T1's trace. The Moon's bright limb, ~4-5 mag/arcsec^2,
fills the fiber (~2 arcsec^2): roughly half Markab's rate, ~1e5 ADU/s,
so 2 s gives a few 1e5, well over the dark. On the FAU (0.265"/px) the
limb is ~1e5 ADU/s a pixel through the 2 % pickoff: 0.05 s is a few
thousand ADU; the exposure adapts either way.

### Worked example (2026-12-16, T4)

At 01:00 UTC the Moon is at alt 51, az 192, 38 % lit, radius 916" (3458
FAU px), its bright limb at PA 247.7. The dry run (nothing contacted)
prints the first placement and rehearses the hunt against fakes with that
Moon, a hidden fiber 90 px from the configured pixel, 2 px/s drift and 8
px pointing jitter:

```
$ python -m robofast.sites.minerva.fiber_sweep limb --telescope T4 \
    --log limb_dry.jsonl --dry-run --at 2026-12-16T01:00:00
Moon at 2026-12-16T01:00:00+00:00: {... 'radius_arcsec': 916.3, 'bright_pa': 247.66,
    'illuminated': 0.38, 'alt': 50.85, 'az': 192.1}
first placement: limb PA 247.7 deg, offset east -847.5" north -348.3" -> slew
    ra 22.704333 h, dec -7.01531 deg (Moon radius 916" = 3458 FAU px)
rehearsal (fakes, hidden fiber at (951.0, 621.0)): exit 0; log limb_dry.jsonl
```

The log's last rows: steps alternating between PA 202.7 and 292.7 (the
limb's orientations 45 deg either side of the midpoint), lit and dark
steps and two straddles, then `found` after 18 steps at (950.98, 621.87),
sigma ~1 px: `dx` +72, `dy` -53 from the configured pixel. On the sky:

1. In the console's **Manual control**, `take` T4 (the enclosure open; do
   not `guide_start`).
2. Run, with the other telescopes free to observe (their traces are not
   counted):

   ```
   python -m robofast.sites.minerva.fiber_sweep limb --telescope T4 \
       --control-dir <the enclosure's control directory> \
       --guider http://<T4 guider> --kiwispec http://<kiwispec> \
       --weather <weather server> --frame-command '<command printing {file}>' \
       --trace-frame <a daylight frame of T4's trace> --light-adu 5 \
       --exptime 2 --max-steps 20 --log limb_T4_<night>.jsonl
   ```

   Each step is ~1 min (mostly KiwiSpec's readout): 20 steps ~25 min.
3. If the first `limb_step` rows show `light` barely over the dark at
   every step, lengthen `--exptime` (3 s); if their `fau` show no `limb`
   kind, the pointing is far off: it searches outward (all lit) or inward (all
   dark) by 2/3 of the field a step, and stops after 5 such steps.
4. `release` T4; put `x`, `y` in T4's guider config (`guide.target`) and
   check it with an `xy` sweep on a star.

## Running it

1. In the console's **Manual control**, `take` the telescope, `slew` to a
   bright star, and `guide_start`; wait for `guiding`.
2. Rehearse the arguments: add `--dry-run` (in-process fakes, nothing is
   contacted; the log looks like the real one, frames named `.test.`).
3. Run the focus sweep:

   ```
   python -m robofast.sites.minerva.fiber_sweep focus --telescope T1 \
       --guider http://<guider host:port> --kiwispec http://<kiwispec host:port> \
       --weather <weather server host:port> --log fibfoc_T1_<night>.jsonl
   ```

   then, on a calm night, the same with `xy` and its own log. A hunt is
   `hunt ... --exptime 30 --frame-command '<command printing {file}>'`,
   with `--mask-frame <a bright T1+T2 frame>` if T1 and T2 observe meanwhile.
4. `guide_stop` and `release` in the console.

## Reading the result

For each offset point, divide its flux (the spectrum's counts, or the FAU
counts) by the mean of its two zero neighbours; reject points whose
`guide.all_guiding` is false or whose wind was high. The offset of the
peak of the normalised flux is the fiber focus offset (in steps:
`offset_steps`) or the fiber offset (in FAU px: `dx_px`, `dy_px`); put it
in the guider's config, restart the guider, and check with one more
sweep.
