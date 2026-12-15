"""The guide loop in the simulator: closed-loop residuals against gain and
frame rate, latency, acquisition onto the fiber, loss and re-acquisition,
offloading, telemetry, and the HTTP service with its sequencer client."""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import time

import numpy as np
import pytest

from robofast.guider.base import ROI, GuiderError, HardwareNotAllowed, RealClock, VirtualClock
from robofast.guider.calibration import Calibration
from robofast.guider.loop import Backlight, GuideConfig, Guider
from robofast.guider.offload import OffloadConfig, Offloader
from robofast.guider.redis_pub import TrackingPublisher
from robofast.guider.service import GuiderRemote, GuiderService, GuiderServiceConfig
from robofast.guider.sim import Fiber, Jitter, SimCamera, SimMount, SimTipTilt, SimWorld
from robofast.guider.tiptilt import MountOffset
from robofast.registry import ValueRegistry

TARGET = (320.0, 240.0)
#: Where the closed-loop table goes when set (CI step summary, the report).
RESULTS = os.environ.get("ROBOFAST_GUIDER_RESULTS")


def _seeing(**kw) -> Jitter:
    """1 px rms seeing with a 1 Hz knee, an 8 Hz wind-shake line of 0.5 px
    and a tracking drift: 0.5"/px plate scale makes it ~0.6" of image
    motion -- a bad night for a 0.7 m telescope's tip/tilt."""
    args = dict(rms=1.0, knee=1.0, shake=[(8.0, 0.5)], drift=(0.05, -0.03), seed=3)
    args.update(kw)
    return Jitter(**args)


def _save(path: str | None, obj) -> None:
    if path:
        with open(path, "w") as f:
            json.dump(obj, f, indent=1)


def _rig(
    clock,
    *,
    star=(322.0, 238.5),
    jitter=None,
    tt_limits=((-100.0, 100.0), (-100.0, 100.0)),
    mount=False,
    config=None,
    world_kw=None,
    tt_kw=None,
):
    tt = SimTipTilt(clock=clock, limits=tt_limits, **(tt_kw or {}))
    world = SimWorld(
        clock=clock,
        star=star,
        jitter=jitter,
        tiptilt=tt,
        tt_matrix=np.array([[0.08, 0.03], [-0.03, 0.08]]),
        **(world_kw or {}),
    )
    cal = Calibration("simtt", "fau", world.tt_matrix.tolist())
    m = mcal = None
    if mount:
        sm = SimMount(clock=clock, tau=0.3, delay=0.05)
        world.mount = sm
        m = MountOffset(sm, max_offset=100.0)
        m.clock = clock
        mcal = Calibration("mount", "fau", world.mount_matrix.tolist())
    cfg = GuideConfig(
        **{
            "target": TARGET,
            "acq_roi": (160, 120, 320, 240),
            "acq_exposure": 0.2,
            "coarse_settle": 1.5,
            "scope": "t2",
            **(config or {}),
        }
    )
    g = Guider(SimCamera(world), cfg, tiptilt=tt, tt_cal=cal, mount=m, mount_cal=mcal, clock=clock)
    return g, world


async def _guide_for(g: Guider, clock, seconds: float) -> float:
    g.start()
    await g.wait_state(("guiding", "failed"), 30)
    assert g.state == "guiding", g.reason
    t0 = clock.now()
    while clock.now() < t0 + seconds:
        await clock.sleep(0.05)
    return t0


def _open_rms(world: SimWorld, t0: float, t1: float) -> float:
    ts = np.arange(t0, t1, 1e-3)
    d = [
        world.jitter.at(t - world.t_origin) + np.asarray(world.star) - np.asarray(TARGET)
        for t in ts
    ]
    return float(np.sqrt(np.mean(np.sum(np.square(d), axis=1))))


# -- closed loop ---------------------------------------------------------------------


async def test_closed_loop_residual_against_gain_and_frame_rate():
    """Residual rms (truth, sampled every ms) for a sweep of gain and frame
    rate on the same seeing, in simulated time."""
    rows = []
    for rate in (25, 100, 400):
        for kp in (0.2, 0.5, 0.8):
            clock = VirtualClock()
            g, world = _rig(
                clock, jitter=_seeing(), config={"exposure": 1 / rate, "gains": {"kp": kp}}
            )
            t0 = await _guide_for(g, clock, 3.0)
            await g.stop()
            closed = world.residual_rms(TARGET, t0 + 1.0, t0 + 3.0)
            rows.append(
                {
                    "rate_hz": rate,
                    "kp": kp,
                    "residual_px": round(closed, 3),
                    "open_px": round(_open_rms(world, t0 + 1.0, t0 + 3.0), 3),
                    "measured_rate_hz": round(g.summary()["loop_rate"], 1),
                }
            )
    print("\nclosed-loop residual (px rms; 1 px rms seeing + 0.5 px 8 Hz shake + drift):")
    for r in rows:
        rate, kp, res, op = r["rate_hz"], r["kp"], r["residual_px"], r["open_px"]
        print(f"  {rate:4d} Hz  kp {kp:.1f}: {res:.3f}  (open {op:.3f})")
    _save(RESULTS, rows)
    by = {(r["rate_hz"], r["kp"]): r["residual_px"] for r in rows}
    for r in rows:
        assert r["residual_px"] < 0.6 * r["open_px"]
        assert r["measured_rate_hz"] == pytest.approx(r["rate_hz"], rel=0.05)
    # Faster is better at a given gain, and at 400 Hz the loop holds the
    # star to a small fraction of a pixel.
    for kp in (0.2, 0.5, 0.8):
        assert by[(400, kp)] < by[(100, kp)] < by[(25, kp)]
    assert by[(400, 0.5)] < 0.2


async def test_latency_on_the_real_clock():
    """Exposure end to command sent, with real compute: the simulated
    camera's rendering (standing in for readout), the centroid, the
    controller and the command."""
    clock = RealClock()
    g, _ = _rig(
        clock,
        jitter=_seeing(rms=0.3),
        config={"exposure": 0.005, "roi_size": 32, "acq_exposure": 0.01},
    )
    g.start()
    await g.wait_state(("guiding", "failed"), 10)
    await asyncio.sleep(1.0)
    await g.stop()
    s = g.summary()
    print(
        f"\nlatency (exposure end -> command sent): median {1e3 * s['latency_median']:.2f} ms,"
        f" p95 {1e3 * s['latency_p95']:.2f} ms, max {1e3 * s['latency_max']:.2f} ms"
        f" (the guider's own processing: median {1e3 * s['processing_median']:.2f} ms,"
        f" p95 {1e3 * s['processing_p95']:.2f} ms);"
        f" loop {s['loop_rate']:.0f} Hz at 5 ms exposures"
    )
    keys = (
        "latency_median",
        "latency_p95",
        "latency_max",
        "processing_median",
        "processing_p95",
        "loop_rate",
    )
    _save(RESULTS and RESULTS + ".latency.json", {k: s[k] for k in keys})
    assert 0 < s["processing_median"] <= s["latency_median"] < 0.02
    assert s["loop_rate"] > 20


# -- acquisition -----------------------------------------------------------------------


async def test_acquisition_offsets_the_mount_then_guides():
    clock = VirtualClock()
    g, world = _rig(clock, star=(380.0, 200.0), mount=True, config={"capture_radius": 5.0})
    t0 = await _guide_for(g, clock, 1.0)
    assert len(g.mount.sent) >= 1
    assert world.residual_rms(TARGET, t0 + 0.5, t0 + 1.0) < 0.2
    assert g.reacquisitions == 0 and not g.alarms


async def test_acquisition_without_a_mount_fails_far_from_the_target():
    clock = VirtualClock()
    g, _ = _rig(clock, star=(380.0, 200.0), config={"max_reacquire": 1})
    g.start()
    await g.wait_state(("failed",), 30)
    assert "no calibrated mount" in g.reason or "acquisition failed" in g.reason
    assert [a.kind for a in g.alarms] == ["acquisition_failed"]


async def test_wrong_mount_calibration_is_not_converging():
    clock = VirtualClock()
    g, _ = _rig(
        clock,
        star=(380.0, 200.0),
        mount=True,
        config={"max_reacquire": 0, "rotation_learn": False},
    )
    g.mount_cal = Calibration("mount", "fau", (-g.mount_cal.m).tolist())  # sign error
    g.start()
    await g.wait_state(("failed",), 60)
    assert "not_converging" in [a.kind for a in g.alarms]


async def test_a_sign_error_in_the_mount_calibration_is_rescued_and_reported():
    """The same sign error is a 180 deg rotation: the first move shows it,
    the acquisition is rescued and the sky-PA check says so
    (test_guider_rotation.py)."""
    clock = VirtualClock()
    g, _ = _rig(clock, star=(380.0, 200.0), mount=True, config={"max_reacquire": 0})
    g.mount_cal = Calibration("mount", "fau", (-g.mount_cal.m).tolist())  # sign error
    g.start()
    await g.wait_state(("guiding", "failed"), 60)
    assert g.state == "guiding", g.reason
    rec = g.rotation.current
    assert rec is not None and abs(abs(rec["theta_deg"]) - 180.0) < 5.0
    kinds = [a.kind for a in g.alarms]
    assert "rotation_rescue" in kinds and "skypa_mismatch" in kinds
    await g.stop()


async def test_star_lost_and_reacquired():
    clock = VirtualClock()
    g, world = _rig(clock, config={"exposure": 0.01, "lost_frames": 5})
    await _guide_for(g, clock, 0.5)
    world.transparency = 0.0  # a cloud
    await g.wait_state(("lost", "acquiring"), 5)
    world.transparency = 1.0
    await g.wait_state(("guiding",), 10)
    assert g.reacquisitions == 1
    assert [a.kind for a in g.alarms] == ["star_lost"]
    await g.stop()


async def test_star_gone_for_good_fails():
    clock = VirtualClock()
    g, world = _rig(clock, config={"exposure": 0.01, "lost_frames": 5, "max_reacquire": 2})
    await _guide_for(g, clock, 0.2)
    world.transparency = 0.0
    await g.wait_state(("failed",), 60)
    assert "star_lost" in [a.kind for a in g.alarms]


async def _lose_and_reacquire(g: Guider, world: SimWorld, clock, guided: float) -> None:
    """Guide ``guided`` s, then a cloud until the star is lost, then clear
    sky (unless the loss failed the guider)."""
    t0 = clock.now()
    while clock.now() < t0 + guided:
        await clock.sleep(0.05)
    assert g.state == "guiding", g.reason
    world.transparency = 0.0
    await g.wait_state(("lost", "acquiring", "failed"), 10)
    world.transparency = 1.0
    await g.wait_state(("guiding", "failed"), 30)


async def test_regression_20261215_a_guider_that_reacquires_and_guides_does_not_fail_on_its_fourth_loss():  # noqa: E501
    """MINERVA T4, 2026-12-15: the star was lost four times in two hours,
    reacquired and guided for up to 35 min after each, and the guider failed
    on the fourth loss ("star lost 4 times"): ``max_reacquire`` counted
    every loss since the start. Losses spaced by ``reacquire_reset`` s of
    guiding now never fail; losses in quick succession still do."""
    assert GuideConfig().reacquire_reset == 60.0
    clock = VirtualClock()
    cfg = {"exposure": 0.01, "lost_frames": 5, "max_reacquire": 3, "reacquire_reset": 2.0}
    g, world = _rig(clock, config=cfg)
    g.start()
    await g.wait_state(("guiding", "failed"), 30)
    for _ in range(6):  # twice max_reacquire, each after sustained guiding
        await _lose_and_reacquire(g, world, clock, 2.5)
        assert g.state == "guiding", g.reason
    assert g.reacquisitions == 6
    assert "star_lost" in [a.kind for a in g.alarms]
    await g.stop()

    # The same losses with the star found and lost again at once: failed.
    clock = VirtualClock()
    g, world = _rig(clock, config=cfg)
    g.start()
    await g.wait_state(("guiding", "failed"), 30)
    for _ in range(4):
        await _lose_and_reacquire(g, world, clock, 0.2)
        if g.state == "failed":
            break
    assert g.state == "failed"
    assert "star lost 4 times" in g.reason
    await g.stop()


async def test_locate_the_backlit_fiber_and_guide_on_the_hole():
    clock = VirtualClock()
    fiber = Fiber(326.4, 243.7, radius=3.0)
    g, world = _rig(
        clock,
        star=(327.0, 245.0),
        jitter=_seeing(rms=0.3, shake=(), drift=(0.0, 0.0)),
        world_kw={"fiber": fiber},
        config={"target": None, "centroider": {"kind": "annulus"}, "exposure": 0.01, "fwhm": 4.0},
    )

    async def backlight(on: bool) -> None:
        world.backlit = on

    g.backlight = Backlight(backlight)
    x, y = await g.locate_fiber()
    assert (x, y) == pytest.approx((326.4, 243.7), abs=0.05)
    assert not world.backlit and g._centroider.name == "annulus"
    t0 = await _guide_for(g, clock, 3.0)
    assert world.residual_rms((x, y), t0 + 1.0, t0 + 3.0) < 0.15
    await g.stop()


# -- offloading, modes, setpoint ---------------------------------------------------------


async def test_offloading_keeps_the_tiptilt_in_range():
    clock = VirtualClock()
    g, world = _rig(
        clock,
        jitter=_seeing(rms=0.2, shake=(), drift=(1.5, -1.0)),  # a bad drift: px/s
        tt_limits=((-60.0, 60.0), (-60.0, 60.0)),
        mount=True,
        config={"exposure": 0.01, "gains": {"kp": 0.5, "ki": 0.02}},
    )
    g.offloader = Offloader(
        g.tiptilt,
        g.tt_cal,
        g.mount,
        g.mount_cal,
        OffloadConfig(threshold=0.4, period=5.0, settle=1.5),
        clock=clock,
    )
    t0 = await _guide_for(g, clock, 15.0)
    await g.stop()
    # Without offloading the drift (1.8 px/s = ~19 units/s) would hit the
    # limit in ~3 s.
    assert g.offloader.count >= 3
    assert world.residual_rms(TARGET, t0 + 1.0, t0 + 15.0) < 0.4
    assert "tiptilt_limit" not in [a.kind for a in g.alarms]


async def test_tiptilt_limit_alarm_without_offloading():
    clock = VirtualClock()
    g, _ = _rig(
        clock,
        jitter=_seeing(rms=0.1, shake=(), drift=(3.0, 0.0)),
        tt_limits=((-30.0, 30.0), (-30.0, 30.0)),
        config={"exposure": 0.01},
    )
    await _guide_for(g, clock, 4.0)
    await g.stop()
    assert "tiptilt_limit" in [a.kind for a in g.alarms]


async def test_open_mode_measures_but_moves_nothing():
    clock = VirtualClock()
    g, _ = _rig(clock, jitter=_seeing(), config={"mode": "open", "exposure": 0.01})
    await _guide_for(g, clock, 0.5)
    await g.stop()
    assert g.tiptilt.moves == 0
    assert g.summary()["residual_rms"] > 1.0


async def test_moving_the_target_does_not_reset_the_controller():
    clock = VirtualClock()
    g, world = _rig(
        clock, jitter=_seeing(rms=0.1, shake=()), config={"gains": {"kp": 0.4, "ki": 0.05}}
    )
    await _guide_for(g, clock, 2.0)
    integ = g.controller.integrator.copy()
    g.set_target(322.0, 241.0)
    np.testing.assert_array_equal(g.controller.integrator, integ)
    t1 = clock.now()
    while clock.now() < t1 + 1.0:
        await clock.sleep(0.05)
    assert world.residual_rms((322.0, 241.0), t1 + 0.5, t1 + 1.0) < 0.2
    await g.stop()


async def test_a_tiptilt_failure_fails_the_guider():
    clock = VirtualClock()
    g, _ = _rig(clock)
    await _guide_for(g, clock, 0.2)
    g.tiptilt.fail = "serial port gone"
    await g.wait_state(("failed",), 5)
    assert "serial port gone" in g.reason
    assert [a.kind for a in g.alarms] == ["device_error"]


def _blip(obj, method: str, until: list[float], clock, make_exc) -> None:
    """``obj.method`` raises ``make_exc()`` while ``clock.now() < until[0]``."""
    orig = getattr(obj, method)

    async def wrapped(*a, **kw):
        if clock.now() < until[0]:
            raise make_exc()
        return await orig(*a, **kw)

    setattr(obj, method, wrapped)


def _mount_timeout():
    """As T2's mount offset failed on 2026-12-11 (tiptilt.MountOffset)."""
    from robofast.guider.base import TipTiltError

    try:
        raise TimeoutError
    except TimeoutError as exc:
        try:
            raise TipTiltError("mount: TimeoutError: ") from exc
        except TipTiltError as e:
            return e


def _camera_timeout():
    """As T4's camera failed on 2026-12-11."""
    from robofast.owner import DeviceTimeout

    return DeviceTimeout("camera/1@127.0.0.1:7154 GET ImageReady: no answer within 10.0 s")


async def _states_during(g: Guider, clock, seconds: float) -> set[str]:
    seen = set()
    t0 = clock.now()
    while clock.now() < t0 + seconds:
        seen.add(g.state)
        await clock.sleep(0.25)
    return seen


@pytest.mark.parametrize("device", ["camera", "tiptilt"])
async def test_a_device_blip_shorter_than_the_grace_is_ridden_through(device):
    """MINERVA 2026-12-11 04:54 MST: a ~30 s network blip timed out T4's
    camera (ImageReady) and T2's mount offset; both guiders failed at once
    and dropped their telescopes from their spectra. A transient error now
    leaves the loop guiding, retried for ``device_grace``."""
    clock = VirtualClock()
    g, _ = _rig(clock, jitter=_seeing(rms=0.1, shake=()))
    await _guide_for(g, clock, 1.0)
    until = [clock.now() + 20.0]
    if device == "camera":
        _blip(g.camera, "expose", until, clock, _camera_timeout)
    else:
        _blip(g.tiptilt, "move_by", until, clock, _mount_timeout)
    frames = g.frames
    assert await _states_during(g, clock, 25.0) == {"guiding"}, g.reason
    assert g.state == "guiding"
    assert g.frames > frames + 10  # guiding again after the blip
    kinds = [a.kind for a in g.alarms]
    assert "device_blip" in kinds and "device_error" not in kinds
    await g.stop()


async def test_a_device_outage_longer_than_the_grace_fails_the_guider():
    clock = VirtualClock()
    g, _ = _rig(clock, config={"device_grace": 30.0})
    await _guide_for(g, clock, 0.5)
    t0 = clock.now()
    _blip(g.camera, "expose", [t0 + 1e9], clock, _camera_timeout)
    await g.wait_state(("failed",), 60)
    assert 30.0 <= clock.now() - t0 <= 30.0 + 2 * g.config.device_retry + 1
    assert "ImageReady" in g.reason
    assert [a.kind for a in g.alarms] == ["device_blip", "device_error"]


async def test_a_camera_that_answers_does_not_hide_a_mount_that_does_not():
    """The outage ends only on a whole guide step (frame and correction)."""
    clock = VirtualClock()
    g, _ = _rig(clock, config={"device_grace": 20.0})
    await _guide_for(g, clock, 0.5)
    t0 = clock.now()
    _blip(g.tiptilt, "move_by", [t0 + 1e9], clock, _mount_timeout)
    await g.wait_state(("failed",), 60)
    assert clock.now() - t0 <= 20.0 + 2 * g.config.device_retry + 1
    assert "mount: TimeoutError" in g.reason


async def test_a_transient_error_while_acquiring_is_retried():
    clock = VirtualClock()
    g, _ = _rig(clock)
    _blip(g.camera, "expose", [clock.now() + 10.0], clock, _camera_timeout)
    g.start()
    await g.wait_state(("guiding", "failed"), 60)
    assert g.state == "guiding", g.reason
    assert "device_error" not in [a.kind for a in g.alarms]
    await g.stop()


async def test_device_grace_zero_fails_at_once():
    clock = VirtualClock()
    g, _ = _rig(clock, config={"device_grace": 0})
    await _guide_for(g, clock, 0.5)
    t0 = clock.now()
    _blip(g.camera, "expose", [t0 + 20.0], clock, _camera_timeout)
    await g.wait_state(("failed",), 5)
    assert clock.now() - t0 < 1.0


async def test_start_refused_without_target_or_calibration():
    clock = VirtualClock()
    g, _ = _rig(clock, config={"target": None})
    with pytest.raises(Exception, match="no target"):
        g.start()
    g.set_target(*TARGET)
    g.tt_cal = None
    with pytest.raises(Exception, match="not calibrated"):
        g.start()


# -- telemetry -------------------------------------------------------------------------


async def test_values_and_tracking_data_are_published():
    class FakeRedis:
        def __init__(self):
            self.calls = []

        def publish(self, channel, message):
            self.calls.append(("publish", channel, message))

    clock = VirtualClock()
    reg = ValueRegistry()
    redis = FakeRedis()
    g, _ = _rig(
        clock, jitter=_seeing(rms=0.3), config={"plate_scale": 0.5, "publish_interval": 0.5}
    )
    g.registry = reg
    g.publisher = TrackingPublisher(redis, plate_scale=0.5)
    await _guide_for(g, clock, 2.0)
    await asyncio.sleep(0.05)  # the executor's sends
    snap = reg.snapshot(["t2"])
    assert snap.current("t2.guide_state") == "guiding"
    assert reg.get("t2.guide_rms").keyword == "GUIDRMS"
    assert reg.get("t2.fiber_x").value == pytest.approx(TARGET[0])
    assert reg.get("t2.guide_rate").value == pytest.approx(50.0, rel=0.05)
    await g.stop()
    assert reg.get("t2.guide_state").value == "stopped"
    assert redis.calls and {c[0] for c in redis.calls} == {"publish"}
    msg = json.loads(redis.calls[-1][2])
    assert set(msg) == {
        "timestamp", "x_mispointing", "y_mispointing", "north_mispointing", "east_mispointing",
        "dx", "dy", "north", "east", "counts", "fwhm", "platescale",
        "roi_x1", "roi_x2", "roi_y1", "roi_y2",
    }  # fmt: skip
    assert msg["platescale"] == 0.5 and msg["roi_x2"] - msg["roi_x1"] == 48


# -- the service -----------------------------------------------------------------------


def _service_config(tmp_path, **kw) -> GuiderServiceConfig:
    d = {
        "name": "t2-guider",
        "scope": "t2",
        "listen": "127.0.0.1:0",
        "port": "fau",
        "calibration_dir": str(tmp_path / "cal"),
        "camera": {"kind": "sim"},
        "tiptilt": {"kind": "sim", "limits": [[-100, 100], [-100, 100]]},
        "mount": {"kind": "sim", "tau": 0.05, "delay": 0.01},
        "backlight": {"sim": True},
        "offload": {"threshold": 0.5, "period": 30},
        "guide": {
            "exposure": 0.01,
            "acq_exposure": 0.05,
            "acq_roi": [200, 160, 240, 160],
            "coarse_settle": 0.3,
            "plate_scale": 0.5,
            "centroider": {"kind": "annulus"},
        },
        "sim": {
            "star": [340.0, 255.0],
            "fiber": {"x": 321.5, "y": 239.5, "radius": 3.0},
            "jitter": {"rms": 0.1, "knee": 1.0, "seed": 5},
            "tt_matrix": [[0.08, 0.03], [-0.03, 0.08]],
        },
    }
    d.update(kw)
    return GuiderServiceConfig.from_dict(d)


async def test_service_end_to_end(tmp_path):
    cfg = _service_config(tmp_path, calibrations={})
    svc = await GuiderService(cfg).start()
    reg = ValueRegistry()
    remote = GuiderRemote(svc.url, scope="t2", registry=reg, acquire_timeout=20, poll_interval=0.2)
    try:
        import httpx

        async with httpx.AsyncClient(base_url=svc.url, trust_env=False, timeout=30) as http:
            st = (await http.get("/status")).json()
            assert st["state"] == "idle" and st["calibrations"]["tiptilt"] is None
            # Not calibrated, no target yet.
            assert (await http.post("/start", json={})).status_code == 409
            r = await http.post("/locate", json={})
            assert r.status_code == 200
            # Located from a noisy backlit frame whose noise draw depends on
            # timing: within a few tenths (CI once saw 0.10 px off), as in
            # test_console_images.
            assert r.json()["target"] == pytest.approx([321.5, 239.5], abs=0.4)
            r = await http.post(
                "/calibrate",
                json={"device": "tiptilt", "step": 80, "exposure": 0.02, "frames": 5},
            )
            assert r.status_code == 200, r.text
            np.testing.assert_allclose(r.json()["matrix"], [[0.08, 0.03], [-0.03, 0.08]], atol=0.01)
            assert (tmp_path / "cal" / "simtt__fau.json").exists()
            r = await http.post(
                "/calibrate",
                json={"device": "mount", "step": 5, "exposure": 0.02, "frames": 3, "settle": 0.3},
            )
            assert r.status_code == 200, r.text
            assert (await http.post("/gains", json={"kp": 0.6, "ki": 0.01})).json()["gains"][
                "kp"
            ] == 0.6
            assert (await http.post("/gains", json={"kp": 9})).status_code == 400

            await remote.start(dec=20.0)
            assert (await http.post("/calibrate", json={"step": 10})).status_code == 409
            assert (await http.post("/start", json={})).status_code == 409
            await asyncio.sleep(1.0)
            st = (await http.get("/status")).json()
            assert st["state"] == "guiding", st["reason"]
            tel = st["telemetry"]
            assert tel["residual_rms"] < 1.0 and tel["loop_rate"] > 20
            assert tel["latency_median"] < 0.02
            assert st["offloads"] == 0
            await remote.check()
            assert reg.get("t2.guide_state").value == "guiding"
            assert reg.get("t2.guide_rms").keyword == "GUIDRMS"
            r = await http.post("/target", json={"x": 322.0, "y": 240.0})
            assert r.json()["target"] == [322.0, 240.0]
            assert (await http.post("/roi", json={"size": 40})).status_code == 200
            assert (await http.post("/exposure", json={"exposure": 0.02})).status_code == 200
            assert svc.guider.config.exposure == 0.02 and svc._default_exposure == 0.02
            assert (await http.post("/mode", json={"mode": "bogus"})).status_code == 400
            recs = (await http.get("/telemetry?n=5")).json()["records"]
            assert len(recs) == 5 and {"latency", "ex", "tt_a"} <= set(recs[0])
            values = (await http.get("/values")).json()
            assert values["t2.guide_state"]["value"] == "guiding"
            assert await remote.stop("done")
            assert (await http.get("/status")).json()["state"] == "stopped"
            assert reg.get("t2.guide_state").value == "stopped"
            with pytest.raises(Exception, match="stopped"):
                remote.started = True
                await remote.check()
            # A target's exposure lasts one /start (onsky 2026-12-11): the
            # next start without one is back at the default (POST /exposure).
            await remote.start(dec=20.0, exposure=0.03)
            # Acquired with it too (onsky 2026-12-11: HIP28035 acquired at
            # the 5 s acq_exposure though its exposure was 15 s).
            assert svc.guider.config.exposure == svc.guider.config.acq_exposure == 0.03
            assert await remote.stop("next target")
            await remote.start(dec=20.0)
            assert svc.guider.config.exposure == 0.02
            assert svc.guider.config.acq_exposure == 0.05  # the config's
    finally:
        await remote.stop("teardown")
        await svc.stop()


async def test_remote_stop_never_raises_and_start_fails_cleanly(tmp_path):
    remote = GuiderRemote("http://127.0.0.1:9", scope="t1", timeout=0.5)
    assert await remote.stop("nobody there") is False
    cfg = _service_config(tmp_path, calibrations={})
    svc = await GuiderService(cfg).start()
    try:
        remote = GuiderRemote(svc.url, scope="t2", acquire_timeout=5)
        with pytest.raises(Exception, match="no target"):
            await remote.start()
        with pytest.raises(Exception, match="not calibrated"):
            await remote.start(target=[321.5, 239.5])
    finally:
        await svc.stop()


async def test_remote_stop_ends_a_poll_whose_cancel_was_lost():
    """A cancel landing inside an httpx request can be lost (the request
    returns normally). The status poll must still end, and stop() must
    return (bounded) and pass on its own caller's cancellation: in the e2e
    night a telescope hung for good in stop() after a spectrum, and once the
    sequencer quarantined itself because the cancel of the generation was
    swallowed there."""
    remote = GuiderRemote(
        "http://127.0.0.1:9", scope="t1", registry=ValueRegistry(), timeout=0.5, poll_interval=0.01
    )
    polls = lost = 0

    async def status():
        nonlocal polls, lost
        polls += 1
        try:
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            if lost:
                raise
            lost += 1  # the first cancel is lost, as inside httpx
        return {"state": "guiding", "telemetry": {}}

    remote.status = status  # type: ignore[method-assign]
    remote.started = True
    remote._poll = asyncio.create_task(remote._poll_loop())
    await asyncio.sleep(0.1)
    poll = remote._poll
    stopping = asyncio.create_task(remote.stop("done"))
    done, _ = await asyncio.wait({stopping}, timeout=2)
    assert done, "stop() hangs on a status poll whose cancel was lost"
    done, _ = await asyncio.wait({poll}, timeout=1)
    assert done, "the status poll outlives stop()"
    n = polls
    await asyncio.sleep(0.1)
    assert polls == n, "the status poll goes on after stop()"

    # stop()'s own caller is cancelled while it waits for that poll: the
    # cancellation reaches the caller (stop() must not swallow it).
    async def slow_status():
        try:
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            await asyncio.sleep(0.3)  # lost, and the request goes on a while
        return {"state": "guiding", "telemetry": {}}

    remote.status = slow_status  # type: ignore[method-assign]
    remote._poll = asyncio.create_task(remote._poll_loop())
    await asyncio.sleep(0.03)  # inside slow_status
    caller = asyncio.create_task(remote.stop("done"))
    await asyncio.sleep(0.05)  # stop() waits for the poll
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(caller, 2)


class _StallingGuider:
    """A guider service stand-in whose ``GET /status`` stalls (longer than
    the client's timeout) for the calls ``stall`` says, as the real one did
    while rendering acquisition frames on its event loop (night 1107)."""

    def __init__(self, states, stall) -> None:
        self.states = list(states)  # what each answered status says (last repeats)
        self.stall = stall  # (n) -> bool: does the n-th status call stall
        self.calls = 0
        self.answered = 0
        self.posts: list[str] = []
        self.server = None

    async def start(self) -> str:
        self.server = await asyncio.start_server(self._conn, "127.0.0.1", 0)
        return f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        self.server.close()

    async def _conn(self, reader, writer):
        try:
            while line := await reader.readline():
                method, path, _ = line.decode().split(" ", 2)
                n = 0
                while (h := await reader.readline()) not in (b"\r\n", b""):
                    k, _, v = h.decode().partition(":")
                    if k.strip().lower() == "content-length":
                        n = int(v)
                if n:
                    await reader.readexactly(n)
                if method == "GET":
                    self.calls += 1
                    if self.stall(self.calls):
                        await asyncio.sleep(1.0)
                    state = self.states[min(self.answered, len(self.states) - 1)]
                    self.answered += 1
                    body = {"state": state, "reason": "", "telemetry": {}}
                else:
                    self.posts.append(path)
                    body = {"stopped": True, "state": "stopped"}
                data = json.dumps(body).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(data)}\r\n\r\n".encode()
                    + data
                )
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()


async def test_remote_rides_out_status_timeouts_while_acquiring_and_guiding():
    """Night 1107: the guider did not answer ``/status`` for ~5 s while
    acquiring; one ReadTimeout failed the observation, three a telescope.
    A status timeout is transient: acquiring, the client asks again until
    ``acquire_timeout``; guiding, ``check`` passes until ``status_failures``
    timeouts in a row."""
    fake = _StallingGuider(["acquiring", "acquiring", "guiding"], stall=lambda n: n <= 3)
    url = await fake.start()
    try:
        remote = GuiderRemote(url, scope="t1", timeout=0.2, acquire_timeout=10, status_failures=3)
        st = await remote.start(dec=10.0)
        assert st["state"] == "guiding" and fake.calls > 3
        assert remote.started and "/stop" not in fake.posts

        # Guiding: two stalls in a row pass, an answer resets the count...
        stall = {fake.calls + 1, fake.calls + 2, fake.calls + 4, fake.calls + 5}
        fake.stall = lambda n: n in stall
        await remote.check()
        await remote.check()
        await remote.check()  # answered
        await remote.check()
        await remote.check()
        # ...and a third in a row fails the guider.
        fake.stall = lambda n: True
        with pytest.raises(GuiderError, match="status unanswered 3 times"):
            await remote.check()
    finally:
        await fake.stop()


async def test_remote_status_that_never_answers_fails_at_acquire_timeout():
    fake = _StallingGuider(["acquiring"], stall=lambda n: True)
    url = await fake.start()
    try:
        remote = GuiderRemote(url, scope="t1", timeout=0.2, acquire_timeout=1.0)
        t0 = time.monotonic()
        with pytest.raises(GuiderError, match=r"not guiding after 1.0 s \(status unanswered"):
            await remote.start()
        assert 1.0 <= time.monotonic() - t0 < 5.0
        assert "/stop" in fake.posts  # stopped, as any failed acquisition
    finally:
        await fake.stop()


async def test_acquisition_frames_render_and_are_searched_off_the_event_loop():
    """The service answers its HTTP API from the event loop the guide loop
    runs on: a full acquisition frame (~1 s to render on a busy computer)
    and the star search over it run in a worker thread (real time), small
    guide windows inline (latency)."""
    import threading

    clock = RealClock()
    g, world = _rig(clock, config={"exposure": 0.005, "roi_size": 32, "acq_exposure": 0.01})
    loop_thread = threading.get_ident()
    renders: list[tuple[int, int]] = []
    selects: list[int] = []
    render, select = world.render, g._select

    def spy_render(roi, t0, t1):
        renders.append((roi.width * roi.height, threading.get_ident()))
        return render(roi, t0, t1)

    def spy_select(frame, hint=None):
        selects.append(threading.get_ident())
        return select(frame, hint)

    world.render = spy_render
    g._select = spy_select
    g.start()
    try:
        await g.wait_state(("guiding", "failed"), 10)
        assert g.state == "guiding", g.reason
        await asyncio.sleep(0.1)
    finally:
        await g.stop()
    big = [t for n, t in renders if n > 256 * 256]
    small = [t for n, t in renders if n <= 256 * 256]
    assert big and loop_thread not in big
    assert small and set(small) == {loop_thread}
    assert selects and loop_thread not in selects


def test_service_hardware_gate(tmp_path):
    for hw in (
        {"tiptilt": {"kind": "sxao", "port": "/dev/ttyUSB0"}},
        {"tiptilt": {"kind": "pi", "usb_serial": "0123"}},
        {"camera": {"kind": "zwo"}},
        {"camera": {"kind": "alpaca", "address": "192.0.2.1:11111"}},
        {"mount": {"kind": "alpaca", "address": "192.0.2.1:11111"}},
    ):
        cfg = _service_config(tmp_path, calibrations={}, allow_hardware=True, **hw)
        with pytest.raises(HardwareNotAllowed):
            GuiderService(cfg, hardware=False)
        cfg = _service_config(tmp_path, calibrations={}, **hw)
        with pytest.raises(HardwareNotAllowed):
            GuiderService(cfg, hardware=True)


async def test_service_with_the_protocol_simulators(tmp_path):
    """The SX AO and PI drivers, each on its protocol simulator, behind the
    service, guiding the simulated star."""
    for tt in (
        {"kind": "sxao-sim", "limits": [[-400, 400], [-400, 400]], "travel": 1000},
        {"kind": "pi-sim"},
    ):
        matrix = (
            [[0.05, 0.0], [0.0, 0.05]] if tt["kind"] == "sxao-sim" else [[40.0, 0.0], [0.0, -40.0]]
        )
        cfg = _service_config(
            tmp_path,
            tiptilt=tt,
            mount=None,
            offload=None,
            calibrations={},
            sim={"star": [322.0, 241.0], "tt_matrix": matrix, "jitter": {"rms": 0.1, "seed": 2}},
            guide={
                "exposure": 0.01,
                "target": [320.0, 240.0],
                "acq_roi": [200, 160, 240, 160],
                "acq_exposure": 0.05,
            },
        )
        svc = await GuiderService(cfg).start()
        try:
            step = 100 if tt["kind"] == "sxao-sim" else 0.1
            cal = await svc.calibrate(
                {"device": "tiptilt", "step": step, "exposure": 0.03, "frames": 4, "settle": 0.05}
            )
            np.testing.assert_allclose(cal.m, matrix, atol=0.05 * np.abs(matrix).max())
            svc.guider.start()
            await svc.guider.wait_state(("guiding", "failed"), 10)
            await asyncio.sleep(0.5)
            s = svc.guider.summary()
            assert svc.guider.state == "guiding" and s["residual_rms"] < 1.0, (tt, s)
        finally:
            await svc.stop()


async def test_cli_rejects_hardware_config_without_flag(tmp_path):
    cfg = tmp_path / "g.json"
    cfg.write_text(
        json.dumps({"allow_hardware": True, "tiptilt": {"kind": "sxao", "port": "/dev/null"}})
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "robofast.guider.service",
        "--config",
        str(cfg),
        "--listen",
        "127.0.0.1:0",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    t0 = time.monotonic()
    _, err = await asyncio.wait_for(proc.communicate(), 60)
    assert proc.returncode == 2, err.decode()
    assert b"allow_hardware" in err and time.monotonic() - t0 < 60


def test_roi_centred_stays_on_the_sensor():
    assert ROI.centred(5, 5, 32, (640, 480)) == ROI(0, 0, 32, 32)
    assert ROI.centred(639, 479, 32, (640, 480)) == ROI(608, 448, 32, 32)
    assert ROI.centred(320, 240, 32, (640, 480)).contains(320, 240)
    assert not math.isnan(ROI.centred(320.4, 240.6, 33, (640, 480)).x)


EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "..", "deploy", "guider.example.json")
with open(EXAMPLE) as _f:
    EXAMPLE_CONFIG = json.load(_f)


async def test_example_config_runs(tmp_path):
    """deploy/guider.example.json: loads, and guides once calibrated."""
    d = dict(EXAMPLE_CONFIG)
    d.update(listen="127.0.0.1:0", calibration_dir=str(tmp_path / "cal"))
    svc = await GuiderService(GuiderServiceConfig.from_dict(d)).start()
    try:
        await svc.guider.locate_fiber()
        cal = await svc.calibrate(
            {"device": "tiptilt", "step": 150, "exposure": 0.02, "frames": 4, "settle": 0.05}
        )
        assert not cal.flip and cal.residual < 0.6
        # The mount's calibration from the simulator's truth (measuring it is
        # covered above; with this seeing it needs long averages).
        world = svc.parts.world
        svc.guider.mount_cal = Calibration("mount", "fau", world.mount_matrix.tolist())
        svc._rebuild_offloader()
        assert svc.guider.offloader is not None
        svc.guider.start()
        assert await svc.guider.wait_state(("guiding", "failed"), 20) == "guiding"
    finally:
        await svc.stop()


async def test_regression_20261211_live_mount_calibration_is_asked_before_each_move():
    # onsky1210: a fixed mount matrix is wrong once an alt-az field turns
    # (T4 spiralled out at HIP111802); the guider now asks a source of the
    # calibration of the moment (robofast.guider.skypa) before every move.
    clock = VirtualClock()
    g, _ = _rig(clock, star=(380.0, 200.0), mount=True, config={"capture_radius": 5.0})
    good = g.mount_cal
    g.mount_cal = Calibration("mount", "fau", (-good.m).tolist())  # stale: would diverge
    asked = []

    async def source():
        asked.append(clock.now())
        return good

    g.mount_cal_source = source
    await _guide_for(g, clock, 1.0)
    assert asked and g.state == "guiding"
    assert "not_converging" not in [a.kind for a in g.alarms]


def _hot_pixel_frame():
    """A full ASI174 frame: a faint star (FWHM ~4.7 px) and one hot pixel
    that integrates brighter (T2's FAU, onsky 2026-12-11)."""
    from robofast.guider.base import Frame

    rng = np.random.default_rng(1211)
    h, w = 1216, 1936
    img = rng.normal(1000.0, 5.0, (h, w))
    yy, xx = np.mgrid[0:h, 0:w]
    img += 300.0 * np.exp(-((xx - 666.0) ** 2 + (yy - 1026.0) ** 2) / (2 * 2.0**2))
    img[1062, 1872] += 12000.0
    return Frame(img.astype(np.float32), ROI(0, 0, w, h), 5.0, 0.0, 5.0)


@pytest.mark.parametrize("fraction, picks_star", [(0.5, True), (1.0, False)])
def test_regression_20261211_brightest_skips_a_hot_pixel(fraction, picks_star):
    clock = VirtualClock()
    g, _ = _rig(
        clock,
        config={
            "target": (951.0, 623.3),
            "select": "brightest",
            "max_star_distance": 1100.0,
            "hot_pixel_fraction": fraction,
        },
    )
    m = g._select(_hot_pixel_frame())
    assert m is not None
    assert (math.hypot(m.x - 666.0, m.y - 1026.0) < 3) is picks_star


def test_regression_20261211_many_hot_pixels_do_not_hide_the_star():
    # onsky 2026-12-11, HIP47741 on T4 at 15 s: 30 hot pixels had brighter
    # smoothed peaks than the star, filled the 20 candidate places and
    # were all rejected, so a clear star 234 px from the fiber gave
    # "no star found" for 180 s.
    from robofast.guider.base import Frame

    rng = np.random.default_rng(47741)
    h, w = 1216, 1936
    img = rng.normal(1460.0, 10.0, (h, w))
    yy, xx = np.mgrid[0:h, 0:w]
    img += 290.0 * np.exp(-((xx - 996.0) ** 2 + (yy - 472.0) ** 2) / (2 * 2.0**2))
    for k in range(40):
        img[40 + 27 * k, 60 + 41 * k] += 9000.0
    frame = Frame(img.astype(np.float32), ROI(0, 0, w, h), 15.0, 0.0, 15.0)
    clock = VirtualClock()
    g, _ = _rig(
        clock,
        config={"target": (879.0, 675.0), "select": "brightest", "max_star_distance": 400.0},
    )
    m = g._select(frame)
    assert m is not None
    assert math.hypot(m.x - 996.0, m.y - 472.0) < 3


async def test_regression_20261211_the_pointing_offset_runs_in_the_guider_not_in_start():
    # onsky 2026-12-11: the pointing offset's mount moves ran inside POST
    # /start and outlasted the client's timeout (GuiderTimeout). Now a
    # one-shot hook of the run, before its first acquisition frame.
    clock = VirtualClock()
    g, _world = _rig(clock, star=(380.0, 200.0), mount=True, config={"capture_radius": 5.0})
    order = []
    real_expose = g.camera.expose

    async def expose(*a, **kw):
        order.append("frame")
        return await real_expose(*a, **kw)

    async def hook():
        order.append("hook")
        await clock.sleep(5.0)  # slow moves: start() must not wait for them

    g.camera.expose = expose
    g.pre_acquire = hook
    await _guide_for(g, clock, 1.0)
    assert order[0] == "hook" and order.count("hook") == 1
    assert g.pre_acquire is None and order[1] == "frame"


def _skypa_cal(good):
    from dataclasses import replace

    return replace(
        good,
        units="arcsec",
        extra={"ra": 9.5, "dec": 51.7, "ha": -1.2, "lat": 31.68, "parang": -40.0,
               "rotator": 2.0, "skypa": 109.4, "source": "live"},
    )  # fmt: skip


async def _acquire_with_sample(sample_on: bool):
    clock = VirtualClock()
    g, _ = _rig(clock, star=(380.0, 200.0), mount=True, config={"capture_radius": 5.0})
    live = _skypa_cal(g.mount_cal)

    async def source():
        return live

    g.mount_cal_source = source
    g.acq_context = {"port": "fau", "target_radec": [142.5, 51.7], "pointing_offset_altaz": None}
    if not sample_on:
        g._take_sample = lambda *a, **kw: None
    await _guide_for(g, clock, 1.0)
    await g.stop()
    return g


async def test_every_acquisition_is_a_pointing_sample_that_moves_nothing():
    # docs/pointing_model.md, "Acquisition samples": the first acquisition
    # frame's star, target pixel, sky PA and correction, kept in the status.
    g = await _acquire_with_sample(True)
    s = g.acq_sample
    assert s is not None and g.status()["acquisition_sample"] is s
    assert s["frame_index"] == 0 and s["converged"] and s["iterations"] >= 1
    assert abs(s["star_px"][0] - 380.0) < 3 and abs(s["star_px"][1] - 200.0) < 3
    assert s["target_px"] == list(TARGET)
    off = np.array(TARGET) - np.array(s["star_px"])
    assert np.allclose(s["offset_px"], off)
    assert np.allclose(s["correction"], g.mount_cal.to_device(off))
    assert s["correction_units"] == "arcsec"
    assert s["sky_pa"]["rotator"] == 2.0 and "source" not in s["sky_pa"]
    assert s["port"] == "fau" and s["target_radec"] == [142.5, 51.7]
    assert s["seconds_to_capture"] > 0 and s["roi"] == [160, 120, 320, 240]
    # Measuring changes no command: the same mount moves without it.
    plain = await _acquire_with_sample(False)
    assert plain.acq_sample is None
    assert np.allclose(np.array(plain.mount.sent), np.array(g.mount.sent))


async def test_a_failing_sample_never_fails_the_acquisition():
    clock = VirtualClock()
    g, _ = _rig(clock, star=(380.0, 200.0), mount=True, config={"capture_radius": 5.0})
    calls = []

    async def source():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("rotator read failed")  # only the sample's read
        return g.mount_cal

    g.mount_cal_source = source
    g.acq_context = {"bad": object()}
    await _guide_for(g, clock, 1.0)
    assert g.state == "guiding" and g.acq_sample is not None
    await g.stop()


# -- wind gusts (MINERVA n20261213) ------------------------------------------------


@pytest.mark.parametrize("wide", [True, False])
async def test_regression_20261213_a_gust_does_not_lose_the_star(wide):
    """n20261213 05:48 MST, gusts 25-40 mph: both FAUs lost HIP46853. A
    gust throws the star further than the centroider's few-pixel search;
    with the wide search the guide window is searched and the star kept,
    without it the frames are bad until the star is lost."""
    clock = VirtualClock()
    g, world = _rig(
        clock,
        config={"exposure": 0.01, "lost_frames": 5, "roi_size": 96, "wide_search": wide},
    )
    await _guide_for(g, clock, 0.5)
    world.star = (world.star[0] + 20.0, world.star[1] - 12.0)  # the gust
    t0 = clock.now()
    while clock.now() < t0 + 1.0:
        await clock.sleep(0.05)
    lost = "star_lost" in [a.kind for a in g.alarms]
    if wide:
        assert not lost and g.state == "guiding"
        assert g.wide_finds >= 1
        assert g.status()["wide_finds"] == g.wide_finds
    else:
        assert lost
    await g.stop()


async def test_the_wide_search_does_not_take_a_brighter_neighbour():
    """The star leaves the window; a star 10x brighter in it is not the
    guide star (its flux is outside lost_flux_fraction of the reference)."""
    clock = VirtualClock()
    g, world = _rig(clock, config={"exposure": 0.01, "lost_frames": 5, "roi_size": 96})
    await _guide_for(g, clock, 0.5)
    world.others = [(TARGET[0] - 25.0, TARGET[1] + 20.0, 10 * world.flux)]
    world.star = (world.star[0] + 300.0, world.star[1])  # gone from the window
    await g.wait_state(("lost", "acquiring", "failed"), 5)
    assert "star_lost" in [a.kind for a in g.alarms]
    assert g.wide_finds == 0
    await g.stop()
