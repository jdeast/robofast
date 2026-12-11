"""Acquisition learns the mount calibration's rotation and scale from the
star's own motion (robofast.guider.loop, "Rotation").

Regression, onsky 2026-12-11 (minerva-notes skypa_analysis_20261211.md):
T4's rotator drifted ~8 deg/h from its reported position. The live sky PA
(legacy's formula, right in itself) was then 42 deg off at 12:00 UTC and
55 deg off by 12:50: each coarse move left 0.7 (then 0.92) of the offset and
turned the star round the target, and every acquisition timed out. The
star's displacement after one move tells the rotation exactly."""

from __future__ import annotations

import json
import math

import numpy as np

from robofast.guider.base import VirtualClock
from robofast.guider.calibration import Calibration, sky_matrix
from robofast.guider.loop import GuideConfig, Guider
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


async def test_regression_20261211_a_42_deg_rotator_error_is_learned_not_spiralled():
    clock = VirtualClock()
    g, _ = _rig(clock, error_deg=42.0)
    assert await _acquire(g) == "guiding", g.reason
    # One move to learn, one or two to arrive.
    assert len(g.mount.sent) <= 3, g.mount.sent
    assert abs(abs(g.rotation_deg) - 42.0) < 3.0  # pixel-space sense (module doc)
    assert "rotator_drift" in [a.kind for a in g.alarms]


async def test_regression_20261211_a_55_deg_rotator_error_is_learned():
    clock = VirtualClock()
    g, _ = _rig(clock, error_deg=-55.0)
    assert await _acquire(g) == "guiding", g.reason
    assert len(g.mount.sent) <= 3, g.mount.sent
    assert abs(abs(g.rotation_deg) - 55.0) < 3.0


async def test_without_learning_a_42_deg_error_spirals_and_fails():
    """What tonight did (and what master's loop does): 0.7 of the offset
    left after each move, the star circling in, out of moves."""
    clock = VirtualClock()
    g, _ = _rig(clock, error_deg=42.0, config={"rotation_learn": False})
    assert await _acquire(g) == "failed"
    assert len(g.mount.sent) >= 6


async def test_a_short_scale_is_learned_like_t1():
    """T1's moves came out ~20% short (gain 0.75-0.85): learned as a scale."""
    clock = VirtualClock()
    g, _ = _rig(clock, scale=0.8)
    assert await _acquire(g) == "guiding", g.reason
    assert abs(g.rotation_scale - 0.8) < 0.05
    assert abs(g.rotation_deg) < 3.0


async def test_a_mirrored_field_is_learned_the_same_way_like_t2():
    """Parity -1 (T2's FAU): the correction lives in pixel space, so the
    mirror is untouched and the same rotation is learned."""
    clock = VirtualClock()
    g, _ = _rig(clock, error_deg=42.0, parity=-1)
    assert await _acquire(g) == "guiding", g.reason
    assert len(g.mount.sent) <= 3, g.mount.sent
    assert abs(abs(g.rotation_deg) - 42.0) < 3.0


async def test_mount_guiding_uses_the_learned_calibration():
    clock = VirtualClock()
    g, _ = _rig(clock, error_deg=42.0)
    g.start()
    await g.wait_state(("guiding", "failed"), 120)
    assert g.state == "guiding"
    fine = g.fine_cal
    assert fine is not None and g.mount_cal is not None
    assert not np.allclose(fine.m, g.mount_cal.m)  # the correction is on
    a = math.radians(g.rotation_deg)
    rot = g.rotation_scale * np.array([[math.cos(a), -math.sin(a)], [math.sin(a), math.cos(a)]])
    assert np.allclose(fine.m, rot @ g.mount_cal.m)
    await g.stop()


async def test_the_rotation_is_carried_to_the_next_acquisition():
    clock = VirtualClock()
    g, world = _rig(clock, error_deg=42.0)
    assert await _acquire(g) == "guiding"
    learned = g.rotation_deg
    # The next target: the star far off again; the carried correction
    # brings it in at once, no relearning needed.
    sent = len(g.mount.sent)
    world.star = (200.0, 330.0)
    assert await _acquire(g) == "guiding", g.reason
    assert len(g.mount.sent) - sent <= 2
    assert abs(g.rotation_deg - learned) < 2.0
    st = g.status()
    assert st["rotation"]["estimates"] >= 1 and abs(st["rotation"]["theta_deg"] - learned) < 2


async def test_a_frame_without_the_star_does_not_corrupt_the_estimate():
    """A frame with no star (cloud) between two moves: the star found after
    it is not paired with the move before, so nothing wrong is learned."""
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
    assert abs(abs(g.rotation_deg) - 42.0) < 3.0


async def test_a_wild_estimate_is_rejected_and_two_drop_the_correction():
    clock = VirtualClock()
    g, _ = _rig(clock)
    g._rot = complex(math.cos(0.5), math.sin(0.5))
    # A different star taken after the move: a 5x "scale".
    assert not g._learn_rotation(np.array([30.0, 0.0]), np.array([150.0, 10.0]))
    assert g._rot != 1
    assert not g._learn_rotation(np.array([30.0, 0.0]), np.array([0.0, 160.0]))
    assert g._rot == 1  # back to the plain calibration
    # Too small a move says nothing.
    assert not g._learn_rotation(np.array([5.0, 0.0]), np.array([0.0, 5.0]))
    assert g._rot == 1


async def test_small_errors_raise_no_alarm():
    clock = VirtualClock()
    g, _ = _rig(clock, error_deg=3.0)
    assert await _acquire(g) == "guiding"
    assert "rotator_drift" not in [a.kind for a in g.alarms]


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


# -- the learned rotation persisted (the automatic calibrateRotator) ----------------


def _learn(g, theta_deg: float) -> None:
    """One accepted estimate of ``theta_deg`` (as a coarse move would give)."""
    a = math.radians(theta_deg)
    p = np.array([40.0, 0.0])
    q = 40.0 * np.array([math.cos(a), math.sin(a)])
    assert g._learn_rotation(p, q)


async def _service(tmp_path, **kw):
    from robofast.guider.service import GuiderService
    from tests.core.test_guider_loop import _service_config

    return await GuiderService(_service_config(tmp_path, **kw)).start()


async def test_the_learned_rotation_survives_a_guider_restart(tmp_path):
    svc = await _service(tmp_path, sky_pa={"rotator_offset": 102.88})
    try:
        _learn(svc.guider, 42.0)
        path = svc.rotation_path()
        assert path is not None and path.exists()
        rec = json.loads(path.read_text())
        assert abs(rec["theta_deg"] - 42.0) < 1e-6 and rec["estimates"] == 1
    finally:
        await svc.stop()
    svc2 = await _service(tmp_path, sky_pa={"rotator_offset": 102.88})
    try:
        g = svc2.guider
        assert abs(g.rotation_deg - 42.0) < 1e-6 and g.rotation_estimates == 1
        rot = svc2.status()["rotation"]
        assert rot["rotator_offset_config"] == 102.88
        assert rot["rotator_offset_learned"] == round((102.88 + 42.0) % 360.0, 2)
        assert rot["age_days"] is not None and rot["age_days"] < 0.01
        # Moves and mount guiding start from it at once.
        plain = Calibration("mount", "fau", [[2.0, 0.0], [0.0, 2.0]])
        assert not np.allclose(g._corrected(plain).m, plain.m)
    finally:
        await svc2.stop()


async def test_a_rotator_home_resets_the_learned_rotation(tmp_path):
    import httpx

    svc = await _service(tmp_path)
    try:
        _learn(svc.guider, -50.0)
        assert svc.rotation_path().exists()
        async with httpx.AsyncClient(base_url=svc.url, trust_env=False, timeout=10) as http:
            r = await http.post("/rotation/reset", json={})
            assert r.status_code == 200, r.text
            assert r.json()["rotation"]["estimates"] == 0
        assert not svc.rotation_path().exists()
    finally:
        await svc.stop()
    svc2 = await _service(tmp_path)
    try:
        assert svc2.guider.rotation_estimates == 0 and svc2.guider.rotation_deg == 0.0
    finally:
        await svc2.stop()


async def test_an_old_learned_rotation_is_not_used(tmp_path):
    from datetime import UTC, datetime, timedelta

    svc = await _service(tmp_path)
    path = svc.rotation_path()
    await svc.stop()
    path.parent.mkdir(parents=True, exist_ok=True)
    old = (datetime.now(UTC) - timedelta(days=8)).isoformat(timespec="seconds")
    path.write_text(json.dumps({"theta_deg": 30.0, "scale": 1.0, "estimates": 3, "utc": old}))
    svc2 = await _service(tmp_path)  # default: 7 days
    try:
        assert svc2.guider.rotation_estimates == 0
    finally:
        await svc2.stop()
    svc3 = await _service(tmp_path, rotation_max_age_days=10.0)
    try:
        assert svc3.guider.rotation_estimates == 3
        assert abs(svc3.guider.rotation_deg - 30.0) < 1e-6
    finally:
        await svc3.stop()
