# Fiber-focus and fiber-position sweeps, and the fiber hunt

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
`test_frames` setting.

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
