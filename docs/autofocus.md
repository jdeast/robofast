# robofast autofocus

Focusing a telescope by *computing* the focus from star sizes measured on
one known side of it, rather than by searching for the smallest star.
`robofast/autofocus.py` (the methods and the runner),
`robofast/autofocus_coarse.py` (the coarse mode),
`robofast/starmeasure.py` (star sizes), `robofast/focusfit.py`
(the fits), `robofast/autofocus_plan.py` (when to focus), and the
sequencer's `kind="autofocus"` observations (design.md section 3.4).
Tests run on a simulated focuser and star field
(`robofast/testing/starfield.py`, `robofast/testing/focus_sim.py`).

## 1. Why it can be deterministic

Defocus by `dz` (microns, at the focal plane) turns a star into the image
of the pupil: a uniformly lit disk, or with a central obstruction an
annulus ("donut"), of outer diameter

    D = |dz| / N                     (N: focal ratio of the beam at the detector)

and its half-flux diameter (HFD) is

    HFD = k D,   k = sqrt((1 + eps^2) / 2)      (eps: obstruction / pupil diameter)

(half the light of an annulus lies inside radius `R sqrt((1 + eps^2)/2)`).
The focuser position `x` (steps) moves the focal plane by

    dz = (x - x_focus) * um_per_step * focal_plane_factor

`um_per_step` is the focuser's step size; `focal_plane_factor` is 1 when the
focuser moves the instrument (the CDK700 Nasmyth focusers) and larger when it
moves the secondary (about `m^2 + 1` for a secondary magnification `m`, as on
the FLWO 60-inch). In unbinned pixels of size `p`, the two arms of the
V-curve are straight lines of slope

    dHFD/dx = k * um_per_step * focal_plane_factor / (N p)    (FocusOptics.hfd_slope)
    dD/dx   =     um_per_step * focal_plane_factor / (N p)    (FocusOptics.donut_slope)

The seeing barely changes this far from focus. Convolving a large annulus
with a symmetric seeing profile spreads light inward and outward about
equally, so the half-flux radius and the outer edge's half-light point
stay where they were. The simulated HFD is within 0.5 % of `k D` once
`D >= 6 x FWHM` and within 0.2 % at `10 x`. The edge is within 0.3 % at
`D >= 6 x FWHM`. Near focus the seeing takes over and the curve rounds into
a hyperbola. So:

* points with `D >= 6 x` the worst expected seeing FWHM give the focus as
  `x - side * HFD / slope`, independent of the seeing;
* two such points on the same side also check the slope; the stars grow
  as you move away from focus, which tells you which side you are on.

**How close is close enough.** A focus error `e` steps leaves a blur of
`e * um_per_step * factor / (N p)` pixels. The tests require that blur to be
under a quarter of the seeing FWHM (`0.25 * FWHM_px * N * p` microns of
focal plane: 24 um at 1", 98 um at 4" for a CDK700 with 9 um pixels at
0.6"/px). For comparison, the diffraction depth of focus at f/6.5 is
about +-110 um.

## 2. Methods

`AutofocusConfig.method`; every run returns an `AutofocusResult` and leaves
the focuser at the new focus (or back where it started, on failure).

### V-curve (`vcurve`, the default): 2 exposures

1. Start from the predicted focus `x0`: the temperature model's, else the
   last measured focus, else the focuser's position.
2. Expose at `x0 + side * far` and `x0 + side * near` (in that order, so
   both are reached travelling toward focus). The offsets are

       near = blur_ratio * FWHM_max / donut_slope + max_start_error
       far  = far_ratio * near

   with `blur_ratio = 6` (the near blur is 6x the worst seeing's FWHM,
   `max_seeing`, default 4") and `far_ratio = 1.5`. `max_start_error` is
   how wrong the prediction may be; adding it keeps both points on the
   chosen side. `near_offset` and `far_offset` override these.
3. Measure the median HFD of the stars in each frame.
4. **Check the slope.** The secant `(HFD_far - HFD_near) / (x_far - x_near)`
   must be `side * slope` within `slope_tolerance` (20 %), using the
   calibrated slope (or the theoretical one).
   * Secant about `-side * slope`: the stars shrank as we moved away
     from the predicted focus, so we are on the **other side**. The focus
     is estimated from the other arm and the two points are taken again
     from there: 4 exposures.
   * Any other mismatch (a cloud, a different star, saturation, a blend,
     too few stars) **falls back to a sweep** (`fallback`; 2 + 9
     exposures). With `fallback: false` the run fails instead.
5. **Focus** = mean over the two points of `x - side * HFD / slope`, minus
   the calibrated arm offset (where the arm's line crosses zero, relative
   to the best focus).
6. Move there, approaching from `side`.

`vcurve_model: "hyperbola"` instead solves the arm's hyperbola
`HFD^2 = a^2 + m^2 (x - z)^2` through both points (it also returns the
seeing `a`). It is exact for Gaussian blur, but a defocused annulus is
not one: it over-corrects and amplifies slope errors, so it is not the
default.

### Donut (`donut`): 1 exposure

1. Expose at `x0 + side * d`, with `d` the larger of `far` and the offset
   at which the donut is `donut_min_ratio` (5) times the worst FWHM.
2. Measure the donut's outer diameter `D` (the radius where the
   azimuthally averaged profile falls to half its plateau, outside).
3. **Focus** = `x - side * D / donut_slope`, minus the calibrated donut
   offset. The donut slope can be computed from the optics alone, so this
   method needs no calibration (a calibration refines it).
4. If the donut is smaller than `donut_min_ratio x FWHM_max`, or there are
   too few stars, fall back to a sweep.

One exposure cannot tell which side of focus it is on: a defocused
annulus looks the same either side without aberrations. So the method
relies on `d > max_start_error`.

### Sweep (`sweep`; also the fallback): 9 exposures

`sweep_points` (9) positions evenly from `x0 + side * W` to `x0 - side * W`
(`W = sweep_half_width`, default `far`), each reached travelling toward
`-side`. Then a robust weighted fit of HFD against position:

* `sweep_fit: "hyperbola"` (default): `HFD = sqrt(a^2 + m(x)^2 (x - x0)^2)`,
  with separate slopes for the two arms, outliers clipped at 4 robust
  sigma. The focus is `x0`, and its error comes from the chi-square
  curvature.
* `sweep_fit: "parabola"`: the legacy fit with its bugs fixed. The weights
  are kept through the sigma clipping, and the vertex is the result.

The focus must lie between the points, with at least 2 points on each side
of it. If the smallest star is at the sweep's edge, the sweep is re-centred
there once (`sweep_recentre`). Otherwise the run fails. The **fit's** focus
is always used: it is never replaced by a model value or by the best single
point.

### Coarse mode (`mode: "coarse"`; also the fallback): from far out of focus

The methods above are the **fine** mode: they start from a focus they can
see. A telescope plugged in for the first time, or one whose focus was
lost, can be so far out that a star's image covers the chip and nothing is
measured. The **coarse** mode (`robofast/autofocus_coarse.py`, first
proposed by Guven Gurkan, PR #132) starts there, on a bright planet or star
(or a field):

1. **The reference.** Two frames of the sky beside the target (the
   sequencer offsets the telescope 2 deg in declination, then returns),
   at the coarse exposure and a quarter of it: the sky and the camera's
   bias, which the frames' light is measured against.
2. **Light.** A frame at the start, then a step either way (`coarse_step`,
   default the focuser's travel / 64), the step doubled until one way is
   lit: the frame's level above the reference, or a measured donut. The
   whole travel unlit stops it ("no light at any focus position").
3. **Climb.** Steps the way the level rises (the defocused disk shrinking
   onto the chip), reversing at half the step when it falls, until one
   whole donut is measured. Still rising at an end of the travel: the
   focus is beyond it, and it says which spacer to add or remove.
4. **Donut.** Two frames a known step apart give the donut's diameter per
   step *as measured* (so neither the focuser's units nor how far it moves
   the focal plane are assumed), and where it reaches zero; it moves
   there, stopping short on its side, until the donut is under 8 seeing
   FWHM (`max_seeing`).
5. **Sweep.** The fine sweep from there, sized by the measured slope (it
   sets `optics.focal_plane_factor` for the run), at an exposure from one
   frame at the handover: a planet alone, whose every point would clip,
   gets `exptime x (FWHM / donut)^2` and `min_stars` 1.

Every frame stays within the camera's `ExposureMin`; a frame that clips is
taken again shorter (but not for a hot pixel, which a shorter exposure does
not change). A focuser that moves by steps (`Absolute` false) is refused
before anything moves. Each step is one line (timeline event
`autofocus_coarse_step`; the run's `details.coarse.lines`).

**As the fallback.** When the fine mode cannot give a focus (no stars, a
failed fit), the coarse mode is run from the same start
(`coarse_fallback`, default true; event `autofocus_fallback` with
`to: "coarse"`), and the result's `used` is `coarse`. It costs the two
reference frames and the approach's frames, and fails back at the start
like any run. Device errors are not caught: they are the telescope's.
Without the sequencer's reference (an `Autofocus` built with no
`sky_beside`) there is no coarse mode and no fallback.

`robofast.autofocus_coarse.bright_target` names a planet or bright star up
(above 30 deg) to focus on, optionally at least a given angle from the Sun.

### Expected exposure counts

| Method | Normal | Wrong side | Inconsistent | + `verify` |
|---|---|---|---|---|
| vcurve | 2 | 4 | 2 + 9 (sweep) | +1 |
| donut | 1 | n/a | 1 + 9 (sweep) | +1 |
| sweep | 9 (+9 if re-centred) | n/a | fails | +1 |
| calibration | 17 | | fails | |

`verify: true` takes one more exposure at the new focus and reports its
FWHM as the seeing.

## 3. Calibration

Calibrate once per telescope, M3 port and filter, and again after anything
changes the optics (a new camera, a collimation). Ask for it like any
other autofocus, with `{"calibrate": true}`: as a plan observation
`{"kind": "autofocus", "autofocus": {"calibrate": true}, "ra_hours": ...,
"dec_deg": ..., "filter": "V", "port": "imager"}`, or as an `AUTO_FOCUS`
request configuration. Choose a field with a few isolated, unsaturated stars
and steady seeing.

The calibration is a sweep of `calibration_points` (17) over
`+-calibration_half_width` (default `1.2 x far`). It does the following:

1. fits the hyperbola, which gives the best focus `x0` and the seeing `a`;
2. on each arm, fits a straight line to the points whose geometric blur is
   at least `arm_min_ratio` (5) times the calibration's FWHM. That gives
   the arm's slope and its zero crossing relative to `x0` (`offset_plus`,
   `offset_minus`; non-zero with spherical aberration or a tilted
   detector);
3. fits the same kind of line to the donut diameters (`donut_plus`,
   `donut_minus`, and their offsets);
4. stores it in the `FocusStore` (a JSON file, `store`) under
   `telescope/port/filter`.

Compare the measured slopes with `FocusOptics.hfd_slope`
(`details.theory_slope` in the result). A large difference means the
optics are not configured right: the focal ratio, the pixel size, or the
focuser's units.

## 4. Focuser units, direction and backlash

Everything is in focuser positions (steps), so the methods do not need to
know which way the focus moves the focal plane:

* `side` (+1 or -1) is the side of focus used, *in focuser positions*.
  Every move ends travelling toward `-side`. When a move would otherwise
  arrive from the other direction, it first goes `backlash` steps past the
  target on `side`. Backlash in the focuser, or play in the mechanism,
  then never shifts the result (`test_backlash_is_taken_out...`).
* Only `|um_per_step * focal_plane_factor|` enters the slopes. A focuser
  that counts the other way, or a manual that has the direction backwards,
  changes nothing. If the manual has the *units* wrong, the calibration
  shows it (measured slope against `theory_slope`).
* TCSGO (the FLWO 60-inch): its focus is in microns of secondary travel.
  The server reports it as steps offset by `focus_min`. Set `um_per_step: 1`
  and `focal_plane_factor` to the secondary's factor, and calibrate. The
  manual may be wrong about focus, so the calibration's measured slope is
  the authority. TCSGO has no Halt; a focuser timeout just raises.
* Limits: `min_position` and `max_position` (default 0 and `MaxStep`). A
  position outside them fails the run before the focuser moves.
* Each move is bounded by `move_timeout`. If it times out the runner tries
  `Halt` and raises `FocuserError`. A move that ends more than
  `position_tolerance` steps from its target also raises `FocuserError`.
  In the sequencer a device error is the telescope's error: back off, then
  give up after repeated errors.

## 5. Star measurement

`robofast/starmeasure.py`, numpy only:

1. Background: clipped means of tiles, interpolated bilinearly, computed
   twice, the second time with the sources masked. A median of integer,
   Poisson-noisy pixels can be off by half an ADU, and a large donut
   aperture turns that into a large HFD error.
2. Detection: smooth the image (sigma about a quarter of the expected star
   size, so a donut is one detection), threshold it, and find connected
   pieces (run-length union-find).
3. Rejection, counted by reason: `saturated` (any aperture pixel at or
   above `measure.saturation`), `edge` (the aperture leaves the image or
   `region`), `blended` (another real source's light reaches the
   aperture), `faint` (S/N), `elongated` (moment ellipticity), and `small`
   (too few pixels, or an HFD under `min_hfd`: hot pixels and cosmic rays).
4. Per star: the aperture is shrunk to where the star's light ends (plus
   a margin for the wings), with a local background annulus. The star gets:
   * **HFD** from a sub-pixel growth curve;
   * **FWHM** from adaptive Gaussian moments;
   * the **donut edge** diameter.
5. The field: medians, and the standard error of the median.

Settings go in `measure` (`MeasureConfig`). The runner sets `smooth` and
`background_box` from the expected star size unless given. `region` limits
the field (`x0, y0, x1, y1`). Set `saturation` near the camera's
non-linearity.

## 6. Temperature model

```json
"model": {"terms": {"{tel}.focuser.temperature": -52.94},
          "reference": {"{tel}.focuser.temperature": 8.95}}
```

    focus = anchor + sum_i c_i (v_i - v_i,anchor)

The `v_i` are value-registry names (`{tel}` becomes the telescope's name).
The **anchor** is the last measured focus, and `v_i,anchor` the values
when it was measured: each successful autofocus re-anchors, and the store
keeps the anchor and its values (`models.<key>`: `anchor`, `values`,
beside `zero_point` and `updated`) per telescope, port and filter. A term
contributes only when its value is valid **at both ends** (now and at the
anchor); otherwise it drops out and the result lists it as missing. (Until
2026-12 a missing value counted as its reference, which silently shifted
the prediction by `c (v_anchor - v_0)`.) A store written before anchors
were kept has only `zero_point`; until its next success the prediction is
the old `zero_point + sum_i c_i (v_i - v_i0)` over the values valid now.
The model only **predicts the starting point**, and **never** replaces a
measured focus. A failed run changes nothing. Every result records the
values it read (`model_values`), the prediction and the terms used
(`details.model`) and, after a success, the new anchor
(`details.model_update`), in the store's history too.

**Value guards.** A value is not believed (it counts as missing) when it
is a temperature (a name containing `temp`) outside -30..45 C, exactly
0.0 (PWI2 reports all zeros when its status freezes), unchanged for more
than an hour (PWI2's status can freeze for hours while it is still
republished with fresh times: the sequencer notes each registry value's
last change), or a `sin:` term outside 0..1. The sequencer's
`focus_value_min_temp`, `focus_value_max_temp`, `focus_value_zero_invalid`
and `focus_value_stale_after` (s; None: never stale) set them
(`robofast.autofocus.ValueGuards`).

The legacy MINERVA model was
`F0 + C0 (T_M1 - T0) + C1 (dT - dT0) + C2 (sin alt - G0)`. The temperature
term reads the focuser's own temperature until the primary's is in the
registry; the **gravity term** is a `sin:` term, the sine of the mount's
altitude (degrees):

```json
"model": {"terms": {"{tel}.focuser.temperature": -52.94, "sin:{tel}.tel.alt": 2220.265},
          "reference": {"{tel}.focuser.temperature": 8.95, "sin:{tel}.tel.alt": 0.7824}}
```

(legacy `telescope_N.ini` C2 and G0, focuser steps = microns;
`robofast.sites.minerva.focus_model.legacy_model` converts a whole legacy set). The
sequencer publishes `{tel}.focuser.temperature` and `{tel}.tel.alt` before
each run, and every result records them (and any model terms) whether the
model uses them or not, so the terms can be **fitted from the autofocus
history** -- the calibration routine:

```sh
python -m robofast.focusmodel --store /var/lib/robofast/focus_t2.json --key t2/imager/- \
    --term "{tel}.focuser.temperature" --term "sin:{tel}.tel.alt"
```

least squares over the successful results of that telescope/port/filter
(terms below `--significance` sigma dropped), printing the coefficients,
their errors, the rms, and the `model` entry for the config. The fitted
model, like any, only predicts where an autofocus starts.

## 7. In the sequencer

* **Observations.** `Observation(kind="autofocus", ra_hours=..., dec_deg=...,
  filter=..., port=..., autofocus={...overrides...})`. The sequencer runs it
  like any light observation: lease, port, filter, slew, all under the
  generation's grants. The focuser grant is fenced with the others. It then
  runs `Autofocus.run()`, or `calibrate()` for `{"calibrate": true}`, with
  the telescope's `AutofocusSetup`: the base config plus overrides by
  `port/filter`, the model and the store. A telescope's `autofocus` entry
  in the enclosure config enables this, and needs its `focuser`.
* **Requests.** A request configuration with `"type": "AUTO_FOCUS"` (as in
  the LCO OCS) and one light instrument config becomes such an observation
  (its filter and port; a positive `exposure_time` overrides the autofocus
  exposure time).
* **Triggers.** `autofocus_triggers` in the enclosure config wraps the plan
  in `AutofocusTriggers`. That inserts an autofocus, on the field, filter
  and port of the next light observation, without taking it from the plan:
  * `start_of_night`: no success yet tonight;
  * `temperature_change`: more than this many degrees C since the last
    success (`temperature_value`, default `{tel}.focuser.temperature`);
  * `fwhm_degradation`: the image pipeline's FWHM (`{tel}.image.fwhm`,
    published when `images.measure_fwhm` is on) above this factor times
    the FWHM just after the last autofocus;
  * `max_interval`: seconds since the last success.

  A failed autofocus is not retried for `retry_after` (30 min). The
  telescope observes on at its old focus meanwhile.
* **The coarse fallback.** The sequencer gives every run the coarse
  mode's reference (two frames 2 deg away in declination, then back on
  the target), so a fine run that finds no focus tries the coarse mode
  before it fails (`coarse_fallback: false` to skip it).
* **Failure is not an error.** An autofocus that finds no focus is
  reported `failed`, with no backoff or park, and the telescope observes
  on. A focuser *device* error is the telescope's error, as usual.
* **Interruptions.** If the autofocus is cut short (a preemption, the
  lease revoked), the focuser may be left defocused. The sequencer keeps
  the position from before the run and moves back to it before that
  telescope's next light observation (event `focus_restored`). A
  `now-after-readout` preemption waits for the whole autofocus, which is a
  few exposures.
* **Results.**
  * Registry values `{tel}.autofocus.*` go into the header of every later
    frame: `AFFOCUS`, `AFFOCERR`, `AFMETHOD`, `AFOK`, `AFNEXP`, `AFTIME`,
    `AFSEEING`.
  * The focus frames are saved with `IMAGETYP = 'FOCUS'`, and `FOCPOS`
    comes from the focuser.
  * Timeline events: `autofocus_start`, `autofocus_point`,
    `autofocus_wrong_side`, `autofocus_fallback`, `autofocus_coarse_step` and
    `autofocus_done`.
  * The plan record gets an `autofocus` entry when the plan keeps one.
  * The store keeps a history of the last 200 runs.

Example: `sites/minerva/autofocus.example.json`.

## 8. Configuration reference

`AutofocusConfig` (the `autofocus` entry; `overrides` keyed `port/filter`,
with `-` for any):

| Field | Default | Meaning |
|---|---|---|
| `optics` | required | `f_ratio`, `pixel_size` (um), `pixel_scale` ("/px), `obstruction`, `um_per_step`, `focal_plane_factor` |
| `method` | `vcurve` | `vcurve`, `donut` or `sweep` |
| `side` | +1 | side of focus used and approached from (focuser positions) |
| `exptime`, `binning`, `roi` | 5 s, camera's, camera's | focus frames; binning and subframe are restored afterwards |
| `max_seeing` | 4" | worst seeing to plan the offsets for |
| `max_start_error` | 0 | how far off the prediction may be (steps) |
| `blur_ratio`, `far_ratio` | 6, 1.5 | near blur / worst FWHM; far / near offset |
| `near_offset`, `far_offset` | derived | explicit offsets (steps) |
| `slope_tolerance` | 0.2 | allowed secant / slope mismatch |
| `vcurve_model` | `linear` | or `hyperbola` |
| `fallback` | true | sweep when the V-curve or donut is inconsistent |
| `donut_offset`, `donut_min_ratio` | derived, 5 | donut offset; least D / worst FWHM |
| `sweep_points`, `sweep_half_width`, `sweep_fit`, `sweep_recentre` | 9, `far`, `hyperbola`, 1 | the sweep |
| `calibration_points`, `calibration_half_width`, `arm_min_ratio` | 17, 1.2 `far`, 5 | the calibration |
| `backlash` | 0 | overshoot before approaching from `side` (steps) |
| `min_position`, `max_position` | 0, `MaxStep` | limits |
| `position_tolerance`, `move_timeout`, `poll_interval` | 2 steps, 120 s, 0.25 s | moves |
| `readout_margin`, `download_timeout` | 60 s, 120 s | exposures |
| `min_stars` | 3 | fewest measured stars per frame |
| `measure` | {} | `MeasureConfig` fields (`saturation`, `region`, ...) |
| `verify` | false | one more exposure at the new focus |
| `mode` | `fine` | `fine` (`method`) or `coarse` (from far out of focus) |
| `coarse_fallback` | true | run the coarse mode when the fine mode fails |
| `coarse_exptime`, `coarse_step` | `exptime`, travel / 64 | the coarse mode's first exposure and step |
| `saturation` | camera's `MaxADU` | full scale, for the coarse mode's clipping |

Also in the entry: `model` (above), `store` (the JSON file, relative to
the config file) and `overrides`.

### Fiber focus offset

On a fiber-fed port the guide camera's best focus need not be the fiber's.
The guider's `autofocus` section (not `AutofocusConfig`) takes
`fiber_focus_offset` (focuser steps, default 0): after each successful FAU
autofocus the focuser moves on to best focus plus the offset, from the
configured side (backlash as for any move), clamped to the travel with a
warning. The result and the FocusStore keep the best focus, so the
temperature model's zero point stays the guide camera's; the result adds
`fiber_focus_offset`, `fiber_focus_offset_mm` (offset x `um_per_step` /
1000), `focuser_position` and `fiber_focus_clamped`. A failed autofocus
gets no offset. The KiwiSpec header's `DEFOCUSn` carries it in mm.
Measured with the fiber-focus sweep (`docs/fiber_sweep.md`); details in
`docs/guider.md`, "Fiber offsets".

### Predicted FAU focus

Focusing the FAU before every spectrum (`fau_autofocus`) costs 4-5 min
every ~30 min, about 15% of a telescope's night. A study of ~4500 legacy
runs found that the previous run plus sin(alt) and the primary mirror's
temperature predict the focus to 90-120 um (a measurement is 40-50 um at
best). The sequencer predicts it before each FAU autofocus
(`robofast.focus_predict`) and, with `fau_autofocus_policy: "predict"`,
skips the measurement when nothing forces one. It ships in **shadow
mode**: the default `"always"` measures before every spectrum as before
and only logs what `"predict"` would have done.

The prediction is the FocusModel above, anchored on the last **accepted**
FAU measurement tonight (success with a finite focus; a result carrying
`accepted: false` is rejected), with the values guarded as above. Its
terms are the telescope's `fau_focus_model` entry in the enclosure config
(`terms`/`reference` as above, coefficients in focuser steps per unit);
without one the prediction is the anchor itself. Example terms (um per
unit sin(alt), um/K of M1):

```json
"fau_focus_model": {"terms": {"sin:{tel}.tel.alt": 635, "{tel}.ota.m1_temp": -82},
                    "reference": {"sin:{tel}.tel.alt": 0.74, "{tel}.ota.m1_temp": 10.5}}
```

`{tel}.ota.m1_temp` is the primary mirror's temperature from PWI's OTA
status (`docs/telemetry.md`). Its uncertainty, each difference measured
from the anchor:

    sigma = sqrt(s0^2 + (a dt_h)^2 + (b |d sin alt|)^2 + (c |d M1|)^2)

infinite when a value with a nonzero coefficient is not valid at both
ends. A measurement is **forced** (the decision's `reasons`) by any of:

| reason | when |
|---|---|
| `no_anchor` | no accepted measurement tonight (the night's first focus) |
| `port_changed` | the anchor was measured through another M3 port |
| `focuser_moved` | the focuser is more than `fau_autofocus_focuser_tolerance` from where it was left (moved by something else, PWI restarted) |
| `focuser_unread` | the guider could not read the focuser |
| `last_failed` | the last FAU autofocus failed or was rejected |
| `anchor_too_old` | the anchor is older than `fau_autofocus_max_anchor_age` |
| `idle` | the telescope's previous FAU focus decision was longer ago than `fau_autofocus_max_idle` |
| `max_consecutive_skips` | `fau_autofocus_max_consecutive_skips` skips in a row (in `"always"` every spectrum is measured, so the shadow never reaches it) |
| `sigma` | sigma > `fau_autofocus_max_sigma` |

With no reason, the measurement may be skipped. In `"predict"` mode the
guider then moves the focuser to the predicted best focus plus
`fiber_focus_offset` (`POST /focus_predicted`: the same move, offset and
clamp as after an autofocus) and the sequencer emits
`fau_autofocus_skipped` (`reason: "predicted"`). A prediction **never**
moves the anchor; if the move fails (`fau_autofocus_predict_failed`) the
FAU is measured instead.

| SequencerConfig field | Default | Meaning |
|---|---|---|
| `fau_autofocus_policy` | `"always"` | `"always"` (measure; shadow log) or `"predict"` |
| `fau_autofocus_max_sigma` | 150 | skip only at or below this sigma (focuser units) |
| `fau_autofocus_sigma_s0`, `_per_hour`, `_per_sinalt`, `_per_m1` | 100, 49, 188, 0 | s0, a, b, c above (from the data study; c kept at 0) |
| `fau_autofocus_max_anchor_age` | 5400 s | |
| `fau_autofocus_max_idle` | 3600 s | |
| `fau_autofocus_focuser_tolerance` | 50 | focuser units |
| `fau_autofocus_max_consecutive_skips` | 2 | |
| `focus_value_min_temp`, `focus_value_max_temp` | -30, 45 C | value guards |
| `focus_value_zero_invalid`, `focus_value_stale_after` | true, 3600 s | value guards |

Events (timeline):

* `fau_autofocus_shadow` (`"always"`, before the run) and
  `fau_autofocus_forced` (`"predict"`, a measurement forced):
  `telescope`, `would_skip`, `reasons`, `predicted`, `sigma` (`"inf"` when
  infinite), `inputs` (the guarded values, the invalid ones and why, the
  anchor with its values and age, the differences, the terms used and
  missing, the focuser now and where it was left, the run of skips).
* `fau_autofocus_shadow_result` (after a measurement that had a
  prediction): `telescope`, `predicted`, `measured`, `error` (measured -
  predicted), `sigma`, `would_skip`.
* `fau_autofocus_skipped` with `reason: "predicted"` (`"predict"`): the
  decision's fields plus `fiber_focus_offset`, `fiber_focus_clamped`,
  `focuser_position`.

The sequencer also passes the values it read to the guider's autofocus
(`values`), so the FAU's FocusStore history records them and keeps them
with its anchor (before, the FAU history had `model_values: {}`: the
guider has no registry of the mount's or the OTA's values).

### Guide star-size drift monitor

While guiding, the guider's FWHM (`{tel}.guide_fwhm`, px, every guider
status poll) is compared with its night's baseline, a running low
percentile of every sample tonight. When the median over the last
`focus_drift_window` s exceeds `focus_drift_ratio` x the baseline, the
sequencer emits `focus_drift_suspected` (`telescope`, `baseline`,
`recent`, `ratio`), at most once per `focus_drift_interval` s per
telescope. It only logs; nothing acts on it.

| SequencerConfig field | Default |
|---|---|
| `focus_drift_monitor` | true |
| `focus_drift_ratio` | 1.3 |
| `focus_drift_window` | 300 s |
| `focus_drift_percentile` | 10 |
| `focus_drift_interval` | 900 s |

## 9. Accuracy: simulation and the sky

Tests: `tests/core/test_autofocus.py`, `test_autofocus_sequencer.py`,
`test_starmeasure.py` (fast tier), and `tests/sim/test_sim_autofocus.py`
(OmniSim's focuser and camera). The scene is a 512x512 camera at 1"/px,
with 13.5 um pixels, f/6.5, a 47 % obstruction and 1 um of focal plane per
step. It has six stars and Moffat seeing. The calibration was made in
2" seeing. The prediction is off by up to 300 steps either way.

Each row below is ten fields. Errors are in steps (= um of focal plane).
The tolerance is a quarter of the seeing FWHM of blur.

| Method | Seeing | RMS error | Max error | Tolerance | Exposures |
|---|---|---|---|---|---|
| vcurve | 1" | 1.7 | 3.1 | 21.9 | 2 |
| vcurve | 2" | 1.6 | 2.8 | 43.9 | 2 |
| vcurve | 3" | 5.4 | 6.7 | 65.8 | 2 |
| vcurve | 4" | 13.9 | 18.0 | 87.8 | 2 |
| donut | 1" | 4.8 | 6.9 | 21.9 | 1 |
| donut | 2" | 2.8 | 3.9 | 43.9 | 1 |
| donut | 3" | 1.5 | 3.0 | 65.8 | 1 |
| donut | 4" | 1.9 | 3.3 | 87.8 | 1 |
| sweep | 1" | 3.2 | 5.1 | 21.9 | 9 |
| sweep | 2" | 4.2 | 6.2 | 43.9 | 9 |
| sweep | 3" | 5.1 | 8.0 | 65.8 | 9 |
| sweep | 4" | 5.3 | 8.0 | 87.8 | 9 |

The V-curve's error grows with the seeing. At 4" the near point
(`D = 6 x FWHM`) still carries about 2 % of seeing excess in its HFD,
which shows up as a bias of about 15 steps. That is a sixth of the
tolerance. Raise `blur_ratio` to trade it for larger donuts.

### On the sky: MINERVA T2's FAU, 2026-04-23

`tests/core/data/minerva_t2_fau_20260423.json` holds this night's position
and HFD tables. They come from the legacy autofocus frames (ZWO ASI174,
0.265"/px, f/6.5), measured with `starmeasure`. The frames themselves are
not in the repository.

| Sweep | Legacy guess | Legacy "New" | Hyperbola (ours) | Parabola (ours) | Seeing |
|---|---|---|---|---|---|
| 0003-0009 | 15686 | 15816 | 15784 +- 66 | 15762 | 2.3" |
| 0531-0537 | 16833 | 16517 | 16507 +- 55 | 16528 | 2.0" |
| 0602-0607 | 15800 | 16400 | 16299 +- 111 | 16285 | 1.9" |

All values are in um. The hyperbola is within 10-100 um of the legacy
result, inside the +-110 um depth of focus. The 0602 sweep is the weakest:
it has one usable star and one repeated position that disagrees by 1.6 px.

**The two-point V-curve on these data.** Calibrate on one sweep's arms,
then compute each arm's focus from the other sweep's two farthest points
on that side. The results differ from that sweep's own fit by -82, +1,
+87 and -17 um (`test_real_two_point_vcurve...`). That is within the depth
of focus, but larger than in simulation. The legacy sweeps only reach
+-900 um, which is a blur of about 2x the seeing FWHM, not the 6x the
V-curve wants. The `hyperbola` two-point variant is off by 500-600 um on
the same points, which is why `linear` is the default.

The fitted arm slopes, 0.014-0.020 px/um, are below the geometric
0.0205 px/um (with the obstruction assumed at 0.47). Seeing still
dominates at these offsets.

So on this FAU the calibration and the runs should go out to about
1700 um (near) and 2600 um (far), which the defaults derive from
`max_seeing`.

Other things these frames show:

* The FAU images have a fixed saturated hot pixel. Their values are
  quantized in steps of 16 ADU (a 12-bit camera).
* There are only one to three stars per frame, and the brightest is often
  saturated.
* In frames 0608-0616 `FOCPOS` stays at 17000 while the HFD drifts from
  16 to 11 px. The legacy record has `nan` there. Either the focuser was
  not where the header says, or the guess and step logic repeated the
  last position.

`min_hfd` (in `measure`) rejects the hot pixels.

## 10. Differences from the legacy autofocus

* `newauto.py` refitted without the weights in its sigma-clipping loop. Its
  "best measured focus" fallback and the model value
  (`guessFocus`) could overwrite the last good focus. Its failure e-mail
  sat after a `return`, so it was never sent. Here:
  * the fit keeps its weights;
  * a failed run returns to where it started, and changes neither the
    model nor the stored focus;
  * a failure is reported to the plan and the timeline.
* `autofocus.py` (2021, not live) and the TRES guider's autofocus (J.
  Eastman, J. Kansky) were parabola sweeps. The sweep here is their fixed
  descendant. The V-curve and donut methods are new.

## 11. Open questions

1. The CDK700 obstruction and the focuser `StepSize` as PWI4 reports them
   (the example config takes the plate scales and pixel sizes from
   minerva-control's `config/*.ini`). Then a calibration per port and
   filter on the sky, out to about 6x the seeing (section 9).
5. The legacy record's repeated position in frames 0608-0616 (section 9):
   check the focuser's reported position against the header on the real
   system.
2. The 60-inch's `focal_plane_factor` and the direction of its focus, once
   TCSGO's focus units are confirmed (docs/tcsgo.md).
3. The legacy focus model's M1 temperature, delta-T and gravity terms need
   those values in the registry.
4. Field curvature and tilt: the HFD is a median over the field. A `region`
   per port, or per-star focus maps, if the FAU or the imager needs them.
