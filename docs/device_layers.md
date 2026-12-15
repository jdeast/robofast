# Device layers: mount geometry, camera profiles and the other hardware classes

Status: design note (2026-12-15). Nothing here is implemented yet; section 3
is the order of the PRs that will do it.

## 0. Decision

ASCOM Alpaca stays the boundary to devices. Every device server
(`robofast/devices/*_server.py`, the guider's backends) presents Alpaca or
a small robofast interface, and the core talks to that. What is missing is
a thin **capability/profile layer** between the core and Alpaca: one small,
frozen object per device that says what kind of device it is and what that
implies, built once from the site config, checked against what the device
reports over Alpaca, and handed to every consumer.

It is not a class hierarchy. There is no `CMOSCamera(Camera)` or
`AltAzMount(Mount)`. A device keeps one driver class per transport; its
*behaviour* differences live in data (a profile) plus a few pure functions
on that data. A camera's role (imager, guider, acquisition, spectrograph
detector) is a config field, not a subclass.

Why now: today each consumer decides for itself what kind of device it is
talking to, from its own config key or an assumption, and the answers
disagree. Section 1 is the evidence.

## 1. Inventory: where type-specific assumptions live today

Line numbers are against master at 3c56e4a.

### 1.1 Mount geometry (alt-az, equatorial fork, German equatorial)

Nothing in the core reads Alpaca `Telescope.AlignmentMode`. Our own
servers report it (`devices/pwi_server.py:2623` 0 = alt-az,
`devices/tcsgo_server.py:1129` 1 = polar, "not German: no pier side"), and
each consumer below states the geometry its own way.

| Where | Assumption | Problem |
|---|---|---|
| `pointing.py:120-125,148,162,206`; `pointmodel.py:240,303,376,739,839,1048` | `mount: "equatorial" \| "altaz"` on the pointing entry, **default `"equatorial"`** | An alt-az CDK700 with no `mount` key gets an equatorial model silently; breaks the "no site defaults in core" rule (design.md 3.10) |
| `pointmodel.py:78-87` | term sets per geometry (`IH/ID` vs `IA/IE`, ...) | right, but keyed on a free string |
| `sequencer.py:4689-4696` | `ALTAZ_TERMS if pc.mount == "altaz" else EQUATORIAL_TERMS` | any typo is "equatorial" |
| `acqpointing.py:28,62,161-180,229` | fits acquisition samples with **alt-az** TPOINT terms only, `phi = s_e*elevation + s_r*rotator` | hard-wired to MINERVA's Nasmyth alt-az |
| `guider/skypa.py:9,101-104` | `skypa = parang + rotator_offset - rotator` | alt-az field rotation by legacy's formula; no elevation term for a Nasmyth port (see 1.4) |
| `guider/offset.py:26-30,291,316-321` | `field_rotation: "none" \| "altaz"`, `sense` | a second statement of field rotation, separate config key |
| `guider/service.py:237-243,682-693` | `sky_pa` config "for an alt-az port whose field turns" | a third; opens `rotator/0` regardless of port |
| `rotcal.py:9-12` | `pa = offset + sense * mechanical`; a port without a rotator has a **constant** PA | true for equatorial or derotated ports only; on an alt-az port without a derotator the PA turns with the parallactic angle |
| `devices/adc_server.py:185,192-196,213,804`; `devices/adc_math.py:128-142` | prism angle follows the sky parallactic angle (`from_altaz`), `latitude` and `pa_offset` in the ADC's own config | right for the 60-inch (equatorial, ADC fixed to the tube); wrong on an alt-az Nasmyth port without derotation |
| `dispatch.py:297-307` | `min_ha`/`max_ha`, `min_az`/`max_az` on every telescope | geometry-neutral but no pier-side or meridian concept |
| `request_model.py:385-392` | `min_ha`/`max_ha` "negative: east of the meridian" | the only meridian notion in the code; no flip planning anywhere |
| `config.py:116-135` | `limits` = `{min_alt, max_alt}` only | no HA/Dec/cable-wrap limits for the console |
| `pointmodel.py:547-573` | sampling grid in alt with HA/Dec limits "outside an equatorial mount's" | geometry passed as a string again |
| `devices/tcsgo_sim.py:107-118`, `devices/pwi_server.py:211,685-688` | `hadec_to_altaz` copies | three copies of the same transform (`pointing.py:251`) |
| `guider/tiptilt.py:619-644,695` | `pulseguide` east/north at a configured `guide_rate` | needs `cos(dec)` handling that depends on the mount's axes; PWI converts itself |

No German-equatorial support exists: `SideOfPier` is reported unimplemented
(`tcsgo_server.py:1156`) and nothing plans a meridian flip.

### 1.2 Cameras (sensor, transport, role)

| Where | Assumption | Problem |
|---|---|---|
| `guider/hardware.py:5,83-113,219-222` | `camera.kind`: `sim \| alpaca \| zwo \| framegrabber` | mixes transport (Alpaca, SDK, grabber) with vendor (ZWO) |
| `guider/camera.py:13,146-243` | ZWO video mode, ROI width multiple of 8, height of 2 (`:212-213`), gain as `ASI_GAIN` | sensor/transport facts inside the driver; "not yet run on a camera" |
| `guider/camera.py:86-92` | forces `BinX/BinY = 1` | correct for a guider, but implicit |
| `guider/camera.py:246-269` | `FrameGrabberCamera` not implemented | FLWO analog guiders have no path |
| `sequencer.py:3953,3972` | `shutter = obs.light or kind.shutter`; `StartExposure(exptime, shutter)` | never reads `HasShutter`: on a shutterless CMOS a "dark" is a light frame unless the roof is closed or a blank filter is in |
| `sequencer.py:6492` | `AbortExposure` or `StopExposure` by `abort_policy` config | `CanAbortExposure`/`CanStopExposure` not read |
| `imaging.py:186-235,406-415` | records `ReadoutMode`, `Gain`, `Offset`, `ElectronsPerADU`, `MaxADU`, `ReadoutModes` | records, never sets: nothing chooses a readout mode |
| `camera_state.py:3-10,22-28` | `ImageReady` believed only once `CameraState` is idle (Andor ASCOM, T1) | a driver quirk applied to every camera |
| `cooling.py:19-25,170-183`; `recovery.py:65`; `discover.py:43,164` | Andor turns its cooler off on connect/disconnect; cooling assumes `SetCCDTemperature` | quirk handling spread over four modules; uncooled CMOS handled only by `Unsupported` |
| `autofocus.py:200-202,1377-1412` | binning and subframe for focus speed | assumes on-chip (CCD) binning saves readout; on CMOS binning is summed in software and saves nothing |
| `skyflats.py:54-60` | `bias = 1000`, `saturation = 60000`, `overhead = 15 s` | constants that are camera and readout-mode facts |
| `dispatch.py:365-368`; `lamps.py:9,60` | `frame_overhead` 10 s (dispatch), 30 s (lamps) | readout time by guess, per module |
| `first_light.py:280-316`; `discover.py:198,244-251` | reads `MaxADU`, `ExposureMin/Max`, `PixelSizeX/Y` | the only place camera capabilities are read, and only for first light |
| `devices/kiwispec_client.py:13-17,524-525,805-838,588-610` | KiwiSpec's SI CCD over SI Image's binary protocol: readout mode, CCD format, dark flag, CCD temperature | a spectrograph detector with its own cooling gate and shutter, outside `cooling.py` |
| `instruments.py:23-27` | `camera_spectrograph` (TRES read by the telescope's camera) | role expressed as instrument type, not camera role |

ASCOM `Camera.SensorType` is the colour pattern (monochrome, RGGB, ...),
not CCD versus CMOS: the sensor technology is not available over Alpaca and
must come from config.

### 1.3 Focusers

| Where | Assumption |
|---|---|
| `autofocus.py:44-46,245,1325-1335` | backlash overshoot from a configured side, in steps |
| `autofocus.py:158-169` | `um_per_step`, `focal_plane_factor` (1 when the focuser moves the instrument, CDK700 Nasmyth; ~m^2+1 when it moves the secondary) |
| `autofocus.py:246-248,1302-1314` | travel from config, else `MaxStep`, else infinite |
| `autofocus.py:875-886` | `Absolute` checked only by the coarse search; relative focusers otherwise unhandled |
| `devices/pwi_server.py:30-32,284-286,2856-2858`; `devices/tcsgo_server.py:43,681,1314-1316` | `TempComp` refused (NotImplemented); travel `focus_min..focus_max`; PWI focuser follows the M3 port |
| `focusmodel.py:1-21`; `imaging.py:200-201` | temperature term from `focuser.temperature`, gravity term `sin(alt)` |
| `guider/service.py:1133-1170,1210` | fiber focus offset clamped to travel, separate config |
| `sites/minerva/fiber_sweep.py:27`, `first_light.py:268-299` | `StepSize`, `Absolute` read ad hoc |

### 1.4 Rotators

Three conventions for the same angle:

| Where | Formula / owner |
|---|---|
| `devices/pwi_server.py:744-745,2872-2877,2938` | `Position = (+/-mech) + rotator_offset`, offset set by `Sync`, **in memory** (lost on restart) |
| `guider/skypa.py:9,101-104`; `guider/service.py:631-645,689-693` | `skypa = parang + rotator_offset - MechanicalPosition`, offset in the guider config (legacy `ROTATOROFFSET`) |
| `rotcal.py:9-12,92-118` | `pa = offset + sense * mechanical`, measured and stored in a `PAStore` read by `imaging.py:324-364` and the FITS writer |

Related: `guider/rotation.py:1-68,289-433` (sky-PA mismatch, drift evidence,
post-home check), `sequencer.py:2520-2540` ("recalibrate rotator_offset"),
`rotator_home_guard.py` (homing is fragile: once a night, parked, evidence
only), `devices/pwi_server.py:36-37,58,289,408,414,1728-1749` (PWI4 reads
only port 1's rotator; home needs `derotatestop`), `sequencer.py:4840-4850`
(rotator calibration reads `MechanicalPosition`). `guider/offset.py:28` says
the MINERVA FAU rotator derotates; `docs/rotcal.md` says the FAU has no
rotator. The T4 sky-PA errors (configured versus measured offset tens of
degrees apart, ~8 deg/h drift on 2026-12-11, docs/guider.md "Rotation") are
what this disagreement costs.

### 1.5 Filter wheels and selectors

| Where | Assumption |
|---|---|
| `sequencer.py:5295-5333` | `_select_named`: `Names` index, `Position` -1 while moving, `InvalidOperation` means "rests between named positions" (calibration stage) |
| `sequencer.py:4405-4408`; `skyflats.py:47-49` | filter order and relative sensitivities in the sky-flat config |
| `devices/tres_frontend_server.py:20`; `devices/kiwispec_aux_server.py:28-33` | the TRES calibration stage and KiwiSpec's iodine stage are FilterWheels; `FocusOffsets` zero |
| nowhere | `FocusOffsets` is never read: per-filter focus lives only in the focus store's key (`focusmodel.py:20`) |

### 1.6 Enclosures

| Where | Assumption |
|---|---|
| `safety.py:320-357` | per-enclosure flags: `park_before_close` ("roll-off roofs"), `require_park_before_close`, `heartbeat_interval/timeout` (Aqawan PAC 60 s), `fault_action` "Faults", `clear_faults_action`, "both shutters" |
| `safety.py:160-180` | a roof that can hit a telescope is a config flag, off by default |
| `emergency.py:4-33` | emergency close is an extra endpoint on the Aqawan server |
| `heartbeat_watchdog.py:5-31` | hardware heartbeat as a Dome `Action` |
| `devices/mearth_roof_server.py`, `devices/no_enclosure_server.py` | roll-off and "no enclosure" as Alpaca Domes |
| nowhere | dome azimuth (`Slaved`, `SlewToAzimuth`, `CanSetAzimuth`): no site has a rotating dome yet |

### 1.7 The rest

| Class | Where | Assumption |
|---|---|---|
| ADC | `devices/adc_server.py`, `adc_mdrive.py`, `adc_math.py` | two counter-rotating MDrive prisms, sky-fixed frame (1.1), legacy deflection table |
| Tip/tilt | `guider/tiptilt.py:1-60`, `guider/hardware.py:116-181` | SX AO (MINERVA T2, never commissioned), PI S-340/E-518 (TRES); not Alpaca, a guider-internal interface |
| Cal stages, lamps | `devices/pi_gcs.py`, `devices/thorlabs_apt.py`, `devices/dynamixel2.py`, `lamps.py:1-70`, `devices/pulizzi_server.py`, `devices/lamp_hours.py`, `devices/calstage_redis.py` | stages as FilterWheels, lamps as Switches with `warmup`, `max_on`, `calstage` |
| PDUs, power | `devices/pdu_server.py:1-14` (APC, SNMP), `devices/pulizzi.py`, `recovery.py:5-60,101-114,162-218` | outlet `writable`/`cycle` flags in the PDU config; `requires_pwi_stop`, `requires_parked` in the ladder policy; nothing types an outlet (panel, inst, network switch) |
| Weather, safety | `weather_sources.py:578-589` (`SOURCE_TYPES` registry), `weather_eval.py`, `weather_server.py` | already a registry with source types: the model to copy |
| Spectrographs | `instruments.py:1-40,163`, `devices/kiwispec_*`, `devices/tres_frontend_server.py` | `INSTRUMENT_TYPES` registry; detector facts inside each client |
| Environmental | `devices/thermal_enclosure.py` (CSV), `devices/kiwispec_aux.py` (chiller), `devices/tc200.py` (iodine heater), `sequencer.py:5993-5996` (PWI OTA temperatures), `imaging.py:201` | each sensor read by its own path; the focus model can use only the focuser's thermometer |
| M3 ports | `sequencer.py:168-182,780`; `devices/pwi_server.py:30-43` | port selection by `port_action`; focuser and rotator follow the M3 implicitly |

### 1.8 What the inventory says

1. Geometry is stated five times (pointing `mount`, guider `sky_pa`, offset
   `field_rotation`, `rotcal` constant PA, ADC parallactic) and never
   checked against the mount.
2. The sky PA has three formulas and three owners of the rotator offset,
   one of them in memory only.
3. Camera behaviour is decided by quirk flags and constants in ~10 modules;
   `HasShutter`, `CanAbortExposure` and readout modes are never acted on.
4. Readout time is guessed separately by dispatch, lamps and sky flats.
5. The pattern that works already exists: `Registry` plus a small spec
   (`guider/hardware.py`, `weather_sources.py`, `instruments.py`,
   `kinds.py`). The profiles below follow it.

## 2. The profile objects

Common rules:

- A profile is a frozen dataclass in `robofast/profiles/<class>.py`, built
  by `from_config(entry, where)` with the same error style as
  `config.camera_entry` (unknown keys refused, site values never
  defaulted).
- `verify(device)` reads the Alpaca capabilities once at connect and
  **refuses to start** on a contradiction (config says alt-az,
  `AlignmentMode` says polar). Alpaca is the truth for what the device
  reports; config is the truth for what Alpaca cannot say (CCD vs CMOS,
  focal-plane factor, homing fragility).
- Profiles hold facts and pure functions. They never talk to hardware
  after `verify`.
- Presets by name (`"preset": "cdk700_pwi2"`) expand to fields, so a site
  config stays short; a field given beside the preset overrides it.

### 2.1 MountGeometry

```python
@dataclass(frozen=True)
class PortGeometry:
    focus: Literal["nasmyth", "cassegrain", "prime", "bent_cassegrain"]
    rotator: Literal["derotating", "free", "none"]
    #: Nasmyth: the field also turns with elevation, sign +1/-1; else 0.
    elevation_sense: int = 0

@dataclass(frozen=True)
class AxisLimits:
    min_alt: float; max_alt: float
    ha: tuple[float, float] | None = None      # hours, equatorial
    dec: tuple[float, float] | None = None
    az: tuple[float, float] | None = None      # cable wrap / neighbours
    meridian_overlap: float | None = None      # deg past the meridian, GEM

@dataclass(frozen=True)
class MountGeometry:
    kind: Literal["altaz", "equatorial_fork", "german_equatorial"]
    latitude: float
    ports: dict[str, PortGeometry]
    limits: AxisLimits

    def pointing_terms(self) -> dict[str, Term]: ...        # pointing.py tables
    def model_coords(self, ha, dec) -> tuple: ...           # (HA,Dec) or (Az,El)
    def field_angle(self, port, ha, dec, rot_mech, cal) -> float: ...
    def field_rate(self, port, ha, dec) -> float: ...       # deg/s; 0 if derotated
    def needs_rotation_tracking(self, port) -> bool: ...
    def pier_side(self, ha) -> Literal["east", "west"] | None: ...
    def flip_between(self, ha0, ha1) -> float | None: ...   # GEM only
    def reachable(self, ha, dec) -> str | None: ...         # None or the reason
```

`field_angle` is the one sky-PA function:
`pa = cal.offset + cal.sense * rot_mech + g(port)`, where `g` is 0 for
equatorial and derotated ports, `q` (parallactic angle) for an alt-az
Cassegrain, `q + elevation_sense * E` for an alt-az Nasmyth port; `cal` is
the `rotcal.PACalibration` for the port, so the offset has one owner, the
`PAStore`, measured and kept with provenance.

Consumers: `pointing.py`, `pointmodel.py`, `sequencer.py` pointing runs,
`acqpointing.py`, `guider/skypa.py`, `guider/offset.py`, `rotcal.py`,
`devices/adc_server.py`, `dispatch.py` (`reachable`, flip time), the
console's manual-slew limits.

Config (enclosure config, per telescope; replaces `pointing.mount`,
`sky_pa`, `field_rotation`, `limits`):

```json
"t1": {"mount": {"preset": "cdk700_altaz",
                 "ports": {"imager": {"focus": "nasmyth", "rotator": "derotating"},
                           "fau":    {"focus": "nasmyth", "rotator": "free", "elevation_sense": 1}},
                 "limits": {"min_alt": 21, "max_alt": 83}}}
```

| Field | Alpaca |
|---|---|
| `kind` | `Telescope.AlignmentMode` 0 alt-az, 1 polar (fork), 2 German; must agree |
| `latitude` | `SiteLatitude` (must agree within 0.01 deg) |
| `pier_side` | `SideOfPier`, `DestinationSideOfPier` (GEM) |
| limits | none in Alpaca; config only |
| ports | none; `port_action` stays a robofast Action |

### 2.2 CameraProfile

```python
@dataclass(frozen=True)
class ReadoutMode:
    name: str; index: int                 # Camera.ReadoutModes
    full_frame_s: float                   # measured
    read_noise_e: float | None = None
    gain: int | None = None; offset: int | None = None

@dataclass(frozen=True)
class CameraProfile:
    sensor: Literal["ccd", "cmos", "emccd", "analog"]
    shutter: Literal["mechanical", "none"]
    readout: Literal["global", "rolling"]
    bias: Literal["overscan", "frames", "pedestal"]
    binning: Literal["hardware", "software"]
    roi_saves_readout: bool
    roi_align: tuple[int, int] = (1, 1)   # ZWO: (8, 2)
    modes: dict[str, ReadoutMode]
    default_mode: str
    bias_level: float                     # ADU, replaces skyflats' 1000
    saturation: float                     # ADU, replaces skyflats' 60000
    cooling: CoolingConfig | None         # cooling.py's, moved here
    transport: Literal["alpaca", "zwo_sdk", "si_image", "framegrabber"]
    role: Literal["imager", "guider", "acquisition", "spectrograph"]
    quirks: frozenset[str] = frozenset()  # "image_ready_stale", "cooler_off_on_connect"

    def readout_s(self, mode=None, roi=None, binning=1) -> float: ...
    def frame_overhead(self, mode=None) -> float: ...
    def can_take_dark(self, blank_filter: bool, enclosure_closed: bool) -> bool: ...
    def focus_binning(self, wanted: int) -> int: ...   # 1 when binning is software
    def align_roi(self, roi) -> ROI: ...
```

Consumers: sequencer (darks, abort, mode selection), `imaging.py`,
`cooling.py`, `camera_state.py` and `recovery.py` (quirks), `autofocus.py`
(binning/ROI), `skyflats.py`, `dispatch.py` and `lamps.py` (overheads),
`guider/hardware.py` and `guider/camera.py` (transport, ROI alignment),
`devices/kiwispec_service.py` (the SI CCD as `role: spectrograph`,
`transport: si_image`), the FITS writer (`READMODE`, `SENSOR`).

Config: the existing `camera` object (`config.py:95`) gains `profile`, so
`camera_entry` returns `(address, profile)`; the guider's `camera` keeps
`kind` as a deprecated alias for `transport` plus a preset (`"zwo"` means
`{"transport": "zwo_sdk", "preset": "zwo_asi174"}`).

| Field | Alpaca |
|---|---|
| `shutter` | `HasShutter` (must agree) |
| `modes` | `ReadoutModes` (names must exist), `ReadoutMode`, `CanFastReadout` |
| binning | `MaxBinX/Y`, `CanAsymmetricBin` |
| gain, offset | `Gain(s)`, `GainMin/Max`, `Offset(s)` |
| `saturation` | `MaxADU`, `FullWellCapacity`, `ElectronsPerADU` (sanity) |
| `cooling` | `CanSetCCDTemperature`, `CanGetCoolerPower` |
| abort | `CanAbortExposure`, `CanStopExposure` |
| `sensor`, `readout`, `bias`, `quirks` | none (`SensorType` is the colour pattern): config only |

### 2.3 FocuserProfile

```python
@dataclass(frozen=True)
class FocuserProfile:
    absolute: bool                         # Focuser.Absolute
    travel: tuple[float, float]            # config, else (0, MaxStep)
    um_per_step: float                     # StepSize
    focal_plane_factor: float              # moves instrument 1; secondary ~m^2+1
    backlash: float; approach_side: int
    max_increment: float | None            # MaxIncrement
    temp_comp: Literal["none", "device", "model"]   # TempCompAvailable/TempComp
    temperature: str | None                # registry key, e.g. "t1.ota.m1_temp"
    follows_port: bool                     # PWI: the focuser of the current M3 port
    def clamp(self, x) -> float: ...
    def approach(self, cur, target) -> list[float]: ...   # backlash path
```

Consumers: `autofocus.py`, `autofocus_coarse.py`, `focusmodel.py`, the
guider's fiber focus (`guider/service.py:1133`), `fiber_sweep.py`.
Config: `telescopes.<t>.focuser` (new key; today the values are spread over
`autofocus` and the PWI server).

### 2.4 RotatorProfile

```python
@dataclass(frozen=True)
class RotatorProfile:
    mode: Literal["derotating", "free", "fixed"]
    range: tuple[float, float] | None      # mechanical, deg
    can_reverse: bool                      # Rotator.CanReverse
    homing: Literal["safe", "fragile", "never"]   # fragile: rotator_home_guard rules
    port: str                              # which M3 port it serves
    readable_on_ports: frozenset[str]      # PWI4: only port 1 reports
```

Rule: the core always reads `MechanicalPosition` and converts through
`MountGeometry.field_angle` with the stored `PACalibration`. Alpaca
`Position` and `Sync` (the PWI server's in-memory offset) are never used for
sky PA. Consumers: `guider/skypa.py`, `guider/rotation.py`,
`rotator_home_guard.py`, `rotcal.py`, `imaging.py`, the recovery ladder.

### 2.5 FilterWheelProfile (wheels and named selectors)

```python
@dataclass(frozen=True)
class SelectorProfile:
    role: Literal["filters", "calstage", "iodine", "cover"]
    names: tuple[str, ...]                 # Names (must agree)
    focus_offsets: dict[str, float]        # FocusOffsets, steps; config overrides
    rests_between: bool                    # calstage: Position may be invalid
    move_timeout: float
    dark_position: str | None              # a blank: makes darks possible on CMOS
```

Consumers: `sequencer._select_named`, autofocus (per-filter offset as the
start point, still re-measured), `skyflats.py`, `CameraProfile.can_take_dark`.

### 2.6 EnclosureProfile

```python
@dataclass(frozen=True)
class EnclosureProfile:
    kind: Literal["clamshell", "rolloff", "dome", "none"]
    shutters: int
    collides_with_unparked: bool           # -> require_park_before_close
    park_before_close: bool
    heartbeat: tuple[float, float] | None  # (interval, device timeout)
    fault_action: str | None
    emergency_endpoint: bool
    azimuth: Literal["none", "slaved", "robofast"]   # dome only
```

Presets `aqawan`, `mearth_rolloff`, `none`; `dome` waits for a site. It
replaces the scattered `SafetyConfig` flags (`safety.py:320-357`) with a
kind plus overrides, and makes the dangerous choice explicit: a `rolloff`
must state `collides_with_unparked`. Alpaca: `Dome.CanSetShutter`,
`CanSetAzimuth`, `CanSlave`, `CanPark`.

### 2.7 The rest (smaller)

| Class | Profile fields | Consumers | Alpaca |
|---|---|---|---|
| ADC | `frame: "sky" \| "tube"` (from the port's geometry), `deflection`, `pa_offset`, `max_zd` | `adc_server.py` gets `field_angle` instead of raw parallactic angle | Switch + 2 Rotators (unchanged) |
| Tip/tilt | `range`, `units`, `max_rate_hz`, `transport` | guider loop, offload | none (guider-internal) |
| Lamps | `warmup`, `max_on`, `needs_selector` (unchanged `LampSpec`) | sequencer, sequences | Switch |
| PDU outlet | `role: "panel" \| "inst" \| "network" \| "lamp" \| "never"`, `cycle`, `requires_parked`, `requires_pwi_stop` | `recovery.py` refuses any rung on `network`/`never` by role, not only by flag | Switch `CanWrite` |
| Weather | unchanged: `SOURCE_TYPES` already is this layer | | SafetyMonitor, ObservingConditions |
| Spectrograph | `InstrumentType` + the detector's `CameraProfile` + `feed: "fiber" \| "slit"` | `instruments.py`, kiwispec, TRES | none |
| Environment | `sensors: {"primary": "t1.ota.m1_temp", "tube": ..., "ambient": ...}` semantic names to registry keys | `focusmodel.py`, the fiber model (3, PR 8), telemetry | ObservingConditions where it exists |

## 3. Migration, in small PRs

Each PR is behaviour-preserving unless it says otherwise, keeps the old
config keys working with a deprecation warning for one release, and adds
the regression tests named. Order is by value over risk.

| # | PR | Files | Guarding tests | Fixes |
|---|---|---|---|---|
| 1 | `MountGeometry` and `AxisLimits`, config parsing, `verify` against `AlignmentMode`/`SiteLatitude`; pointing derives `mount` from it; a pointing entry without geometry becomes an error, not "equatorial" | new `profiles/mount.py`; `config.py`, `sequencer_service.py:332-335`, `pointing.py`, `pointmodel.py`, `sequencer.py:4689`, `sites/*/*.json` | new `test_profiles_mount.py`; `test_pointing.py`, `test_pointing_first_run.py`, `test_pointmodel_sequencer.py`, `test_tcsgo_server.py`, `test_pwi.py` | silent equatorial model on an alt-az CDK700 |
| 2 | One sky-PA path: `MountGeometry.field_angle` with `PAStore` as the offset's owner; `skypa.py`, `offset.py` (`field_rotation`) and `rotcal.py` call it; the guider opens the rotator of its own port | `guider/skypa.py`, `guider/offset.py`, `guider/service.py:237,631-693`, `rotcal.py`, `imaging.py:324-364`, `acqpointing.py` | `test_guider_skypa.py`, `test_rotcal.py`, `test_offset_guiding.py`, `test_guider_rotation.py`, `test_acqpointing.py`; fault-night case: rotator offset off by 65 deg and drifting 8 deg/h must be caught at the first acquisition | T4 rotator ~65 deg from its configured angle; the FAU-PA contradiction between rotcal and offset guiding |
| 3 | `CameraProfile` (sensor, shutter, modes, bias, saturation, transport, role) on `telescopes.<t>.camera`; `HasShutter`/`CanAbortExposure` checked; darks on a shutterless camera need `can_take_dark`; readout time feeds dispatch, lamps and sky flats | new `profiles/camera.py`; `config.py:95`, `sequencer.py:3953,6492`, `imaging.py`, `skyflats.py:54-60`, `dispatch.py:365-368`, `lamps.py:60`, `fits_writer.py` | `test_imaging.py`, `test_sim_sequences.py`, `test_dispatch.py`, `test_dispatch_speed.py`, `test_skyflats.py`, new `test_profiles_camera.py` (a CMOS dark with the roof open is refused) | dark frames with light on a shutterless CMOS; wrong visit durations |
| 4 | Guider camera = transport + profile: `zwo`/`alpaca`/`framegrabber` become transports, ZWO ROI alignment from the profile, `kind` kept as alias | `guider/hardware.py`, `guider/camera.py`, `sites/minerva/guider_t*.example.json` | `test_guider_hardware.py`, `test_guider_parts.py`, `test_sim_guider.py` | ZWO direct-SDK switch becomes a config change |
| 5 | Camera quirks by name: `image_ready_stale`, `cooler_off_on_connect` move out of `camera_state.py`, `cooling.py`, `discover.py`, `recovery.py` into the profile | those four | `test_cooling.py`, `test_cooling_fault.py`, `test_recovery.py`, `test_discover.py`, `test_powercycle_recovery.py` | T1 Andor behaviour documented in one place |
| 6 | `RotatorProfile`: mode, homing fragility (the guard reads it), readable ports; sky PA never from Alpaca `Position`/`Sync` | `rotator_home_guard.py`, `sequencer.py` rotator paths, `devices/pwi_server.py` docs only | `test_pwi_rotator_home.py`, `test_guider_rotation.py`, a fault night: a home that does not fix the PA disables homing | rotator homing only on evidence |
| 7 | `FocuserProfile`: travel, step, focal-plane factor, backlash, absolute, temperature source; autofocus and the fiber focus read it | `autofocus.py`, `autofocus_coarse.py`, `focusmodel.py`, `guider/service.py:1133-1210` | `test_autofocus.py`, `test_autofocus_coarse.py`, `test_autofocus_sequencer.py`, `test_focusmodel.py`, `test_sim_autofocus.py` | focus model limited to the focuser's thermometer |
| 8 | Fiber-position model: the guide setpoint as `fiber(alt, temperature, rotator)`, constant by default, fitted from acquisition samples and fiber sweeps; uses PR 2's geometry and the environment map | `guider/loop.py:166-171`, `guider/service.py`, `acqpointing.py`, `sites/minerva/fiber_sweep.py` | `test_fiber_offsets.py`, `test_acqpointing.py`, `test_guider_fiber_flux.py`, new regression with a fiber drifting with altitude | FAU flexure: fiber position drifting with altitude and temperature |
| 9 | `SelectorProfile`: filters vs calstage vs iodine, `FocusOffsets` read, `rests_between` instead of catching `InvalidOperation`, `dark_position` | `sequencer.py:5295-5333`, `skyflats.py`, `devices/tres_frontend_server.py`, `devices/kiwispec_aux_server.py` | `test_sim_filterwheel.py`, `test_tres_frontend.py`, `test_kiwispec_stage.py` | |
| 10 | `EnclosureProfile` with presets; `SafetyConfig` flags derived; `rolloff` must state collisions | `safety.py`, `supervisor_service.py`, `sites/*` | `test_safety.py`, `test_mearth_roof.py`, `test_no_enclosure.py`, `test_aqawan_server.py`, `test_open_on_fresh_weather.py` | |
| 11 | ADC follows `field_angle` of its port (refuses an alt-az port without derotation unless the geometry gives the angle); latitude from the mount | `devices/adc_server.py`, `devices/adc_math.py` | `test_adc.py` (legacy test vectors unchanged) | ADC reuse beyond the 60-inch |
| 12 | PDU outlet roles; the ladder refuses `network`/`never` by role | `devices/pdu_server.py`, `recovery.py` | `test_pdu.py`, `test_powercycle_recovery.py`, `test_recovery.py` | a network-switch outlet can never enter a ladder, whatever its flags |
| 13 | Environment map: semantic sensor names to registry keys | `imaging.py`, `focusmodel.py`, `telemetry.py`, `devices/thermal_enclosure.py` | `test_focusmodel.py`, `test_telemetry.py`, `test_pwi_telemetry.py` | |
| 14 | German equatorial: pier side, flip planning in dispatch and the sequencer | `dispatch.py`, `sequencer.py`, `profiles/mount.py` | new fault night with a flip mid-visit | only when a GEM site is configured |

Every PR runs the full local tier set (fast, alpaca-sim, e2e, fault nights,
pre-commit). PRs 2, 3 and 8 change behaviour at night and go in by day
with a shadow night first: the new value is computed and logged beside the
old one, and switched on once they agree or the difference is understood.

## 4. Non-goals and risks

Non-goals:

- No inheritance tree of device classes, and no change to any device
  server's Alpaca behaviour on the wire.
- No replacement of Alpaca by a robofast device protocol. The guider's
  tip/tilt and KiwiSpec's SI camera stay non-Alpaca, behind the profile.
- No new hardware in these PRs; no dome slaving and no GEM until a site
  needs them (PR 14).
- The weather layer stays as it is (`SOURCE_TYPES` already does this).

Risks:

- **A profile that lies.** Config and device disagree and the core trusts
  config. Mitigation: `verify` at connect, refusing on contradiction, and
  the FITS header records the profile fields used.
- **Third-party drivers that lie about capabilities** (Andor's `ImageReady`
  is one): Alpaca is checked, not trusted blindly; quirks name the known
  lies.
- **Behaviour change during nights** (sky PA, darks, fiber setpoint):
  shadow first, switch by day, every change with a seeded regression test.
- **Config churn across sites:** presets keep site files short; old keys
  are read for one release with a warning; `sites/` examples change in the
  same PR as the parser.
- **Over-abstraction:** a profile field that no consumer reads is not
  added. Each field above names its consumer.
- **The Nasmyth elevation term** in `field_angle` (absent from legacy's
  `skypa` formula) must be settled by measurement (`rotcal` at several
  elevations, or the `acqpointing` "rotating" model's fitted `s_e`) before
  PR 2 switches over; until then the shadow log shows both.
