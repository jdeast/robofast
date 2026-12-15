"""Every acquisition double-checks the sky PA from its own coarse moves
(robofast.guider.rotation): measured and reported always, applied only to
rescue a failing acquisition, evidence for a rotator home only when
several agree, and an override only when a home did not fix it.

Regression, onsky 2026-12-11 (minerva-notes skypa_analysis_20261211.md):
T4's rotator drifted ~8 deg/h from its reported position. The live sky PA
(legacy's formula, right in itself) was then 42 deg off at 12:00 UTC and
55 deg off by 12:50: each coarse move left 0.7 (then 0.92) of the offset and
turned the star round the target, and every acquisition timed out. The
star's displacement after one move tells the rotation exactly."""

from __future__ import annotations

import cmath
import json
import math

import numpy as np

from robofast.guider.base import VirtualClock
from robofast.guider.calibration import Calibration, sky_matrix
from robofast.guider.loop import GuideConfig, Guider
from robofast.guider.rotation import RotationMonitor
from robofast.guider.sim import SimCamera, SimMount, SimWorld
from robofast.guider.tiptilt import MountOffset

TARGET = (320.0, 240.0)
#: Tonight's first T4 offset: 248 px at a 0.265"/px plate scale is ~66";
#: here 0.5"/px, so ~130 px keeps the star inside the 640x480 sim frame.
STAR = (420.0, 160.0)


def _rig(
    clock: VirtualClock,
    *,
    error_deg: float = 0.0,
    scale: float = 1.0,
    parity: int = 1,
    star=STAR,
    config=None,
):
    """A guider with mount guiding only (T1/T4: no tip/tilt) whose mount
    calibration believes PA 30 while the camera really sits at
    ``30 + error_deg`` (and moves ``scale`` times what the calibration
    predicts)."""
    world = SimWorld(clock=clock, star=star, pa=30.0 + error_deg, parity=parity, seed=5)
    sm = SimMount(clock=clock, tau=0.3, delay=0.05)
    world.mount = sm
    m = MountOffset(sm, max_offset=300.0)
    m.clock = clock
    believed = -np.linalg.inv(sky_matrix(world.plate_scale, 30.0, parity)) / scale
    cal = Calibration("mount", "fau", believed.tolist())
    cfg = GuideConfig(
        **{
            "target": TARGET,
            "acq_exposure": 0.2,
            "coarse_settle": 1.5,
            "capture_radius": 4.0,
            "select": "brightest",
            "max_star_distance": 400.0,
            "max_reacquire": 0,
            "scope": "t4",
            **(config or {}),
        }
    )
    g = Guider(SimCamera(world), cfg, mount=m, mount_cal=cal, clock=clock)
    return g, world


async def _acquire(g: Guider) -> str:
    g.start()
    await g.wait_state(("guiding", "failed"), 120)
    state = g.state
    await g.stop()
    return state


def _kinds(g) -> list[str]:
    return [a.kind for a in g.alarms]


async def test_regression_20261211_a_42_deg_error_is_rescued_within_the_acquisition():
    clock = VirtualClock()
    g, _ = _rig(clock, error_deg=42.0)
    assert await _acquire(g) == "guiding", g.reason
    # One move to measure, one or two to arrive.
    assert len(g.mount.sent) <= 3, g.mount.sent
    rec = g.rotation.current
    assert rec is not None and abs(abs(rec["theta_deg"]) - 42.0) < 3.0 and rec["significant"]
    assert rec["rescued"]
    assert "rotation_rescue" in _kinds(g) and "skypa_mismatch" in _kinds(g)
    assert "rotator_drift" not in _kinds(g)  # one acquisition is not evidence


async def test_regression_20261211_a_55_deg_error_is_rescued():
    clock = VirtualClock()
    g, _ = _rig(clock, error_deg=-55.0)
    assert await _acquire(g) == "guiding", g.reason
    assert len(g.mount.sent) <= 3, g.mount.sent
    assert abs(abs(g.rotation.current["theta_deg"]) - 55.0) < 3.0


async def test_without_rescue_a_42_deg_error_spirals_but_is_still_reported():
    """What tonight did (master's loop): 0.7 of the offset left after each
    move, out of moves. Measuring alone still raises skypa_mismatch."""
    clock = VirtualClock()
    g, _ = _rig(clock, error_deg=42.0, config={"rotation_learn": False})
    assert await _acquire(g) == "failed"
    assert len(g.mount.sent) >= 6
    assert "skypa_mismatch" in _kinds(g) and "rotation_rescue" not in _kinds(g)
    assert abs(abs(g.rotation.current["theta_deg"]) - 42.0) < 3.0


async def test_the_rescue_is_not_carried_to_the_next_acquisition():
    """The sky PA is a constant: a rescue serves one acquisition only."""
    clock = VirtualClock()
    g, world = _rig(clock, error_deg=42.0)
    assert await _acquire(g) == "guiding"
    assert g.rotation.rescued  # this acquisition's guiding uses it
    world.star = (200.0, 330.0)
    g.start()
    await g.wait_state(("acquiring",), 10)
    await clock.sleep(0.1)  # its first frame: before any move
    assert not g.rotation.rescued  # the next one starts from the configured angle
    await g.wait_state(("guiding", "failed"), 120)
    assert g.state == "guiding", g.reason
    await g.stop()
    resc = [a for a in g.alarms if a.kind == "rotation_rescue"]
    assert resc and resc[0].count == 2  # rescued again, not carried
    assert g.rotation.status()["records"] == 2


async def test_a_small_error_is_measured_not_applied():
    clock = VirtualClock()
    g, _ = _rig(clock, error_deg=3.0)
    assert await _acquire(g) == "guiding"
    rec = g.rotation.current
    assert rec is not None and abs(abs(rec["theta_deg"]) - 3.0) < 1.5
    assert not rec["significant"] and not rec["rescued"]
    assert not {"skypa_mismatch", "rotation_rescue", "rotator_drift"} & set(_kinds(g))


async def test_a_short_scale_is_measured_like_t1():
    """T1's moves came out ~20% short: converging anyway, no rescue; the
    scale is in the record."""
    clock = VirtualClock()
    g, _ = _rig(clock, scale=0.8)
    assert await _acquire(g) == "guiding", g.reason
    rec = g.rotation.current
    assert abs(rec["scale"] - 0.8) < 0.05 and abs(rec["theta_deg"]) < 3.0
    assert not rec["rescued"] and not rec["significant"]


async def test_a_mirrored_field_is_rescued_the_same_way_like_t2():
    clock = VirtualClock()
    g, _ = _rig(clock, error_deg=42.0, parity=-1)
    assert await _acquire(g) == "guiding", g.reason
    assert len(g.mount.sent) <= 3, g.mount.sent
    assert abs(abs(g.rotation.current["theta_deg"]) - 42.0) < 3.0


async def test_a_frame_without_the_star_does_not_corrupt_the_estimate():
    """A frame with no star (cloud) between two moves: the star found after
    it is not paired with the move before."""
    clock = VirtualClock()
    g, world = _rig(clock, error_deg=42.0, config={"coarse_iterations": 8})
    cam = g.camera
    real = cam.expose
    calls = {"n": 0}

    async def expose(exposure, roi, gain):
        calls["n"] += 1
        world.transparency = 0.0 if calls["n"] == 2 else 1.0
        return await real(exposure, roi, gain)

    cam.expose = expose
    assert await _acquire(g) == "guiding", g.reason
    assert abs(abs(g.rotation.current["theta_deg"]) - 42.0) < 3.0


async def test_three_acquisitions_that_agree_are_evidence():
    clock = VirtualClock()
    g, world = _rig(clock, error_deg=42.0)
    for star in (STAR, (200.0, 330.0), (430.0, 330.0)):
        world.star = star
        assert await _acquire(g) == "guiding", g.reason
    ev = g.rotation_status()["evidence"]
    assert ev is not None and ev["acquisitions"] == 3 and abs(abs(ev["theta_deg"]) - 42.0) < 3.0
    assert "rotator_drift" in _kinds(g)


# -- the monitor's rules, on numbers ---------------------------------------------


def _monitor(**cfg):
    alarms: list[tuple[str, dict]] = []
    m = RotationMonitor(GuideConfig(**cfg), lambda kind, msg, **extra: alarms.append((kind, extra)))
    return m, alarms


def _acq(m, theta_deg: float, moves=(100.0,), context=None) -> dict | None:
    """One acquisition whose moves of these sizes each measured ``theta_deg``."""
    m.begin()
    for size in moves:
        p = complex(size, 0.0)
        assert m.step(p, p * cmath.rect(1.0, math.radians(theta_deg)))
    return m.end(context or {"scope": "t4", "port": "fau", "skypa": 85.0, "rotator": 351.8})


def test_one_significant_acquisition_raises_skypa_mismatch_at_once():
    m, alarms = _monitor()
    rec = _acq(m, 8.0, moves=(150.0, 60.0))
    assert rec["significant"]
    kinds = [k for k, _ in alarms]
    assert kinds == ["skypa_mismatch"]
    extra = alarms[0][1]
    assert extra["scope"] == "t4" and extra["port"] == "fau" and extra["rotator"] == 351.8
    assert extra["skypa_config_deg"] == 85.0 and extra["skypa_measured_deg"] == 93.0
    assert extra["sigma_deg"] < 1.0


def test_a_noisy_acquisition_is_logged_not_raised():
    """Small moves measure the angle poorly (1.5 px seeing / 25 px ~ 3.4
    deg): 8 deg on them is not significant."""
    m, alarms = _monitor()
    rec = _acq(m, 8.0, moves=(25.0,))
    assert rec["sigma_deg"] > 3.0 and not rec["significant"]
    assert alarms == []


def test_the_estimate_weights_large_moves():
    m, _ = _monitor()
    m.begin()
    m.step(complex(200, 0), complex(200, 0) * cmath.rect(1, math.radians(10.0)))
    m.step(complex(25, 0), complex(25, 0) * cmath.rect(1, math.radians(40.0)))
    est = m.estimate()
    assert 10.0 < est["theta_deg"] < 11.0  # the 25 px move barely counts


def test_a_wild_estimate_is_rejected():
    m, _ = _monitor()
    m.begin()
    assert not m.step(complex(30, 0), complex(150, 10))  # a 5x "scale": another star
    assert not m.step(complex(5, 0), complex(0, 5))  # too small a move
    assert m.estimate() is None


def test_evidence_needs_three_significant_agreeing_acquisitions():
    m, alarms = _monitor()
    _acq(m, 42.0)
    _acq(m, 41.0)
    assert m.evidence is None
    _acq(m, 3.0)  # not significant: the run starts again
    _acq(m, 42.0)
    _acq(m, 43.0)
    assert m.evidence is None
    _acq(m, 42.5)
    assert m.evidence is not None and abs(m.evidence["theta_deg"] - 42.5) < 1.0
    assert [k for k, _ in alarms].count("rotator_drift") == 1
    m2, _ = _monitor()
    for t in (42.0, -40.0, 42.0):  # significant but not agreeing
        _acq(m2, t)
    assert m2.evidence is None


def test_after_a_home_an_angle_back_near_the_configuration_is_verified():
    m, alarms = _monitor()
    for t in (42.0, 42.0, 42.0):
        _acq(m, t)
    m.homed()
    assert m.verify_pending and m.evidence is None
    _acq(m, 0.5)
    assert not m.verify_pending and m.verified_utc is not None
    assert m.override == 1 and "skypa_offset_changed" not in [k for k, _ in alarms]


def test_still_off_after_a_home_is_skypa_offset_changed_and_an_override():
    m, alarms = _monitor()
    for t in (42.0, 42.0, 42.0):
        _acq(m, t)
    m.homed()
    _acq(m, 41.0)
    assert "skypa_offset_changed" in [k for k, _ in alarms]
    assert m.override_info is not None and abs(m.override_info["theta_deg"] - 41.0) < 0.01
    assert abs(math.degrees(cmath.phase(m.correction())) - 41.0) < 0.01
    # Measured against the override from then on: no new evidence.
    rec = _acq(m, 0.3)
    assert not rec["significant"] and abs(rec["theta_vs_config_deg"] - 41.3) < 0.01
    assert m.evidence is None


async def test_progress_says_what_the_acquisition_is_doing():
    """onsky 2026-12-11: the sequencer's 180 s timeout reported
    "(acquiring: )": the reason is empty until an acquisition ends."""
    clock = VirtualClock()
    g, _ = _rig(clock, error_deg=42.0, config={"rotation_learn": False, "coarse_settle": 30.0})
    g.start()
    await g.wait_state(("acquiring",), 10)
    await clock.sleep(40.0)
    st = g.status()
    assert st["state"] == "acquiring" and st["reason"] == ""
    assert st["progress"].startswith("step ") and "px from the target" in st["progress"]
    await g.stop()


async def test_regression_20261211_the_acquire_timeout_says_where_the_acquisition_is():
    """The sequencer's client: an acquisition still running at
    ``acquire_timeout`` reported "(acquiring: )". Now it reports the
    guider's progress."""
    import pytest

    from robofast.guider.base import AcquisitionFailed
    from robofast.guider.service import GuiderRemote

    remote = GuiderRemote("http://127.0.0.1:9", scope="t4", acquire_timeout=0.3, poll_interval=0.1)

    async def call(method, path, body=None, timeout=None):
        return {}

    async def status():
        return {
            "state": "acquiring",
            "reason": "",
            "progress": "step 4: star 60.8 px from the target",
        }

    async def stop(why=""):
        return None

    remote._call, remote.status, remote.stop = call, status, stop
    with pytest.raises(AcquisitionFailed, match=r"acquiring: step 4: star 60\.8 px"):
        await remote.start()


# -- the record and the override persisted ------------------------------------------


async def _service(tmp_path, **kw):
    from robofast.guider.service import GuiderService
    from tests.core.test_guider_loop import _service_config

    return await GuiderService(_service_config(tmp_path, **kw)).start()


async def test_the_record_survives_a_restart_and_is_not_applied(tmp_path):
    svc = await _service(tmp_path, sky_pa={"rotator_offset": 102.88})
    try:
        _acq(svc.guider.rotation, 42.0)
        path = svc.rotation_path()
        assert path is not None and path.exists()
        assert len(json.loads(path.read_text())["records"]) == 1
    finally:
        await svc.stop()
    svc2 = await _service(tmp_path, sky_pa={"rotator_offset": 102.88})
    try:
        rot = svc2.status()["rotation"]
        assert rot["records"] == 1 and rot["override"] is None
        assert svc2.guider.rotation.correction() == 1  # a record, not an offset
        assert rot["rotator_offset_config"] == 102.88
        assert rot["rotator_offset_measured"] == round((102.88 + 42.0) % 360.0, 2)
        assert rot["age_days"] is not None and rot["age_days"] < 0.01
    finally:
        await svc2.stop()


async def test_an_override_is_kept_with_its_date_and_expires(tmp_path):
    import httpx

    svc = await _service(tmp_path)
    try:
        async with httpx.AsyncClient(base_url=svc.url, trust_env=False, timeout=10) as http:
            r = await http.post("/rotation/override", json={"theta_deg": 12.5, "reason": "FAU"})
            assert r.status_code == 200, r.text
            assert r.json()["rotation"]["override"]["theta_deg"] == 12.5
            r = await http.post("/rotation/homed", json={})
            assert r.json()["rotation"]["verify_pending"] is True
        path = svc.rotation_path()
    finally:
        await svc.stop()
    svc2 = await _service(tmp_path)
    try:
        assert svc2.status()["rotation"]["override"]["theta_deg"] == 12.5
        assert abs(math.degrees(cmath.phase(svc2.guider.rotation.correction())) - 12.5) < 1e-6
    finally:
        await svc2.stop()
    d = json.loads(path.read_text())
    d["override"]["since"] = "2026-11-01T00:00:00+00:00"  # 40 days old
    path.write_text(json.dumps(d))
    svc3 = await _service(tmp_path)
    try:
        assert svc3.status()["rotation"]["override"] is None
        assert svc3.guider.rotation.correction() == 1
    finally:
        await svc3.stop()


async def test_a_mount_calibration_jogs_large_by_default(tmp_path):
    """A 10" jog (~38 px) measured the angle to ~2-3 deg; with no step the
    jog is as large as stays on the chip (legacy calibrateRotator: 75% of
    the way to the frame edge), capped by the mount's largest offset."""
    svc = await _service(tmp_path, calibrations={})
    try:
        cal = await svc.calibrate({"device": "mount", "exposure": 0.02, "frames": 2, "settle": 0.3})
        cap = svc.guider.mount.max_offset
        assert cal.step > 10.0 and cal.step <= 0.45 * cap + 1e-9
        world = svc.sim_world if hasattr(svc, "sim_world") else None
        if world is not None:
            np.testing.assert_allclose(cal.m, world.mount_matrix, rtol=0.05, atol=0.05)
    finally:
        await svc.stop()


# -- wind shake (JDE 2026-12-15) ------------------------------------------------------

#: T4 on n20261214: 9-23 mph gusts shook the star 6-17 px rms between 3 s
#: guide frames, and reacquisitions after a lost star moved it 50-90 px.
#: Here ~20 px rms (14 px an axis), slow enough to survive 3-5 s exposures.
SHAKE = {"rms": 14.0, "knee": 0.1, "duration": 512.0, "dt": 0.02}
T4_TIMING = {"exposure": 3.0, "acq_exposure": 5.0, "coarse_settle": 3.0, "capture_radius": 30.0}
#: Three acquisitions: 130, 92 and 75 px from the fiber.
SHAKE_STARS = (STAR, (250.0, 300.0), (380.0, 285.0))


async def _windy_night(error_deg: float, shake: dict, config=None, seed: int = 4):
    from robofast.guider.sim import Jitter

    clock = VirtualClock()
    g, world = _rig(clock, error_deg=error_deg, config={**T4_TIMING, **(config or {})})
    g.camera.readout = 2.0
    world.jitter = Jitter(seed=seed, **shake)
    states = []
    for star in SHAKE_STARS:
        world.star = star
        g.start()
        states.append(await g.wait_state(("guiding", "failed"), 600))
        if g.state == "guiding":
            await clock.sleep(60.0)  # guide frames: the shake the next one is measured against
        await g.stop()
    return g, states


ROTATION_ALARMS = {"skypa_mismatch", "rotator_drift", "rotation_rescue"}


async def test_regression_20261215_wind_shake_does_not_raise_a_rotator_drift_alarm():
    """T4, n20261214: the rotator was right where it said (or not: the
    shake could not tell), yet three short reacquisitions in 20 px shake
    read +62 to +70 deg, rescued with it and raised ``rotator_drift``. Each
    move is now weighed against the star's shake: the guide frames before it,
    or repeated frames when there are none."""
    g, _ = await _windy_night(0.0, SHAKE)
    assert not ROTATION_ALARMS & set(_kinds(g)), [(a.kind, a.message) for a in g.alarms]
    recs = list(g.rotation.records)
    assert len(recs) == 3 and g.rotation.evidence is None
    # The shake was measured, not assumed: repeated frames on the first,
    # the guide frames before it on the others.
    assert recs[0]["noise_source"].endswith("repeated frames") and recs[0]["noise_px"] > 8.0
    assert all(r["noise_source"] in ("guide frames", "move fit") for r in recs[1:])
    assert all(r["noise_px"] > 8.0 for r in recs[1:])
    # and the quoted sigma is the shake's (~noise / move), not 1.5 px seeing.
    assert all(r["sigma_deg"] > 2.0 for r in recs)
    # The same night without the gate (master's rule: 1.5 px seeing, every
    # move counts) cried wolf.
    g0, _ = await _windy_night(
        0.0,
        SHAKE,
        {"rotation_noise_ratio": 0.0, "rotation_noise_frames": 0, "rotation_noise_age": 0.0},
    )
    assert ROTATION_ALARMS & set(_kinds(g0))


async def test_a_real_65_deg_rotator_error_is_still_detected_and_rescued():
    """The gate must not hide a real rotator error: 65 deg (T4's reading of
    n20261214) on a steady night is rescued on every acquisition and is
    evidence for a rotator home."""
    g, states = await _windy_night(65.0, {"rms": 0.5})
    assert states == ["guiding"] * 3
    kinds = set(_kinds(g))
    assert {"rotation_rescue", "skypa_mismatch", "rotator_drift"} <= kinds
    ev = g.rotation_status()["evidence"]
    assert ev is not None and abs(abs(ev["theta_deg"]) - 65.0) < 3.0
    assert all(not r["excluded"] and r["excluded_moves"] == 0 for r in g.rotation.records)


async def test_a_real_65_deg_error_shows_through_the_shake_on_long_moves():
    """130 px moves in 20 px shake measure the angle to ~9 deg: a 65 deg
    error is still evidence for a home."""
    g, _ = await _windy_night(65.0, SHAKE, seed=2)
    assert "rotator_drift" in _kinds(g)
    ev = g.rotation_status()["evidence"]
    assert abs(abs(ev["theta_deg"]) - 65.0) < 10.0


def test_regression_20261215_t4s_short_reacquisition_moves_are_excluded():
    """The numbers of T4's 19:20 MST reacquisition (n20261214): a 70 px move
    read +68 deg after 16 px rms shake on the guide frames before it. 70 px
    is 4.4 times the shake (+-13 deg a move): excluded, no alarm, and the
    evidence run is left alone."""
    m, alarms = _monitor()
    for _ in range(2):
        _acq(m, 42.0)  # two significant acquisitions in a row
    m.begin(16.0)
    p = complex(70.4, 0.0)
    assert not m.step(p, p * 1.2 * cmath.rect(1.0, math.radians(68.2)))
    assert m.estimate() is None
    assert m.maybe_rescue(1.24, True) is None
    rec = m.end({"scope": "t4", "port": "fau", "skypa": 145.5})
    assert rec["excluded"] and not rec["significant"] and rec["excluded_moves"] == 1
    assert abs(rec["theta_deg"] - 68.2) < 0.1 and rec["sigma_deg"] > 10.0
    assert rec["noise_px"] == 16.0 and rec["noise_source"] == "guide frames"
    assert [k for k, _ in alarms].count("skypa_mismatch") == 2  # the two before only
    assert len(m._run) == 2 and m.evidence is None
    # The same move on a still night counts.
    m.begin(2.0)
    assert m.step(p, p * cmath.rect(1.0, math.radians(68.2)))


def test_a_significant_rotation_with_unknown_noise_asks_for_repeated_frames():
    m, _ = _monitor()
    m.begin()
    p = complex(130.0, 0.0)
    m.step(p, p * cmath.rect(1.0, math.radians(12.0)))
    assert m.needs_noise()  # 12 deg on 1.5 px seeing: significant, if the seeing is all
    m.set_noise(25.0, "4 repeated frames")
    assert not m.needs_noise()
    est = m.estimate()
    assert est is not None and est["sigma_deg"] > 10.0  # 25 px / 130 px
    assert m.maybe_rescue(0.9, False) is None  # not significant: no rescue


def test_three_moves_measure_their_own_noise():
    """From three moves on, their scatter about the common rotation is a
    noise estimate (no guide frames needed)."""
    m, _ = _monitor()
    m.begin()
    for size, theta in ((300.0, 2.0), (250.0, -4.0), (200.0, 6.0)):
        p = complex(size, 0.0)
        m.step(p, p * cmath.rect(1.0, math.radians(theta)))
    noise, source = m.noise()
    assert source == "move fit" and noise > 10.0
