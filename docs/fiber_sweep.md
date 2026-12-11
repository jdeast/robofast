# Fiber-focus and fiber-position sweeps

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
`--allow-unknown-wind`. If the guider is not guiding within
`--guide-wait` s (default 120) after a move, it stops.

What it touches: the guider's `POST /focus_offset` and `POST
/fiber_offset` (the guider service must run a release that has them), and
the KiwiSpec service's `POST /expose` (through its queue, as client
`fiber_sweep/<telescope>`, waiting up to `--queue-wait` s behind other
clients). It never slews and never takes or releases the manual session.
Whether the spectra are test frames is the KiwiSpec service's
`test_frames` setting.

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

   then, on a calm night, the same with `xy` and its own log.
4. `guide_stop` and `release` in the console.

## Reading the result

For each offset point, divide its flux (the spectrum's counts, or the FAU
counts) by the mean of its two zero neighbours; reject points whose
`guide.all_guiding` is false or whose wind was high. The offset of the
peak of the normalised flux is the fiber focus offset (in steps:
`offset_steps`) or the fiber offset (in FAU px: `dx_px`, `dy_px`); put it
in the guider's config, restart the guider, and check with one more
sweep.
