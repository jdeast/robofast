"""Guide stamps (robofast/guider/guide_stamps.py): every guide frame's
pixels around the fiber, one FITS file each, with where the stamp sits on
the detector in its header (MINERVA 2026-12-13: the exposure meter, flux
midpoints, contamination and focus studies need the pixels, for m/s RVs)."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime

import numpy as np
import pytest
from astropy.io import fits

from robofast.clock import NightRule
from robofast.guider.base import RealClock, VirtualClock
from robofast.guider.calibration import Calibration
from robofast.guider.guide_stamps import GuideStamps, GuideStampsConfig, cut_stamp
from robofast.guider.loop import GuideConfig, Guider
from robofast.guider.service import GuiderService, GuiderServiceConfig
from robofast.guider.sim import Jitter, SimCamera, SimTipTilt, SimWorld

TT = [[0.08, 0.03], [-0.03, 0.08]]
TARGET = (320.0, 240.0)
SITE = {"timezone": "America/Phoenix"}


def _guider(clock, *, star=(322.0, 238.5), **config) -> Guider:
    tt = SimTipTilt(clock=clock, limits=((-100.0, 100.0), (-100.0, 100.0)))
    world = SimWorld(
        clock=clock,
        star=star,
        jitter=Jitter(rms=0.05, knee=1.0, shake=[], drift=(0.0, 0.0), seed=7),
        tiptilt=tt,
        tt_matrix=np.array(TT),
    )
    cfg = GuideConfig(
        **{
            "target": TARGET,
            "acq_roi": (160, 120, 320, 240),
            "acq_exposure": 0.2,
            "scope": "t2",
            "exposure": 0.05,
            "plate_scale": 0.334,
            "guide_stamps": True,
            **config,
        }
    )
    return Guider(
        SimCamera(world), cfg, tiptilt=tt, tt_cal=Calibration("simtt", "fau", TT), clock=clock
    )


async def _run(g: Guider, clock, seconds: float) -> None:
    g.start()
    assert await g.wait_state(("guiding", "failed"), 30) == "guiding", g.reason
    t0 = clock.now()
    while clock.now() < t0 + seconds:
        await clock.sleep(0.1)


def _files(d):
    return sorted(d.glob("*.fits"))


async def test_every_guide_frame_is_a_stamp_that_knows_where_it_was(tmp_path):
    """96 px guide window, 64 px stamps: one file per guide frame in the
    night's directory, centred on the fiber; the header's origin maps stamp
    pixels back to the detector (the star's peak lands on STARX/STARY)."""
    clock = RealClock()
    g = _guider(clock, roi_size=96, stamp_size=64, exposure=0.02)
    cfg = GuideStampsConfig.from_dict(
        {"dir": str(tmp_path), "size": 64, "interval": 0.2, "site": SITE}
    )
    st = GuideStamps(g, cfg)
    st.start()
    try:
        await _run(g, clock, 1.0)
        await g.stop()
    finally:
        await st.stop()
    night = NightRule.from_site(SITE).name(datetime.now(UTC))
    files = _files(tmp_path / night)
    assert len(files) == st.written > 20 and st.failures == 0
    assert files[0].name == f"{night}.t2.guide.000001.fits"
    assert st.status()["file"] == str(files[-1])
    starts = []
    for p in files:
        with fits.open(p) as hdul:
            h, data = hdul[0].header, hdul[0].data
        assert data.shape == (64, 64)
        assert h["IMAGETYP"] == "GUIDE" and h["TELESCOP"] == "t2" and h["NIGHT"] == night
        assert (h["WINNX"], h["WINNY"]) == (96, 96)
        x0, y0 = h["XORGSUBF"], h["YORGSUBF"]
        assert (h["LTV1"], h["LTV2"]) == (-x0, -y0)
        # NOAO sections, 1-based inclusive: the stamp and the window read.
        assert h["DETSEC"] == f"[{x0 + 1}:{x0 + 64},{y0 + 1}:{y0 + 64}]"
        wx, wy = h["WINX0"], h["WINY0"]
        assert h["DATASEC"] == f"[{wx + 1}:{wx + 96},{wy + 1}:{wy + 96}]"
        # Centred on the fiber, inside the window.
        assert (h["FIBERX"], h["FIBERY"]) == TARGET
        assert x0 + 32 == round(h["FIBERX"]) and y0 + 32 == round(h["FIBERY"])
        assert h["WINX0"] <= x0 and x0 + 64 <= h["WINX0"] + h["WINNX"]
        if h["VALID"]:
            j, i = np.unravel_index(np.argmax(data), data.shape)
            assert abs(x0 + i - h["STARX"]) <= 1.5 and abs(y0 + j - h["STARY"]) <= 1.5
        assert h["EXPTIME"] == pytest.approx(0.02)
        assert h["PLTSCALE"] == pytest.approx(0.334) and h["FIBERRAD"] > 0
        assert "STARFLUX" in h and "CORRX" in h
        t0 = datetime.fromisoformat(h["DATE-OBS"])
        assert t0 < datetime.fromisoformat(h["DATE-END"])
        starts.append(t0)
    assert starts == sorted(starts)


async def test_a_window_smaller_than_the_stamp_is_saved_whole(tmp_path):
    clock = VirtualClock()
    g = _guider(clock, roi_size=48, stamp_size=64)
    st = GuideStamps(g, GuideStampsConfig.from_dict({"dir": str(tmp_path), "size": 64}))
    await _run(g, clock, 0.5)
    await g.stop()
    assert await st.flush() is True
    [night] = [d.name for d in tmp_path.iterdir()]
    with fits.open(_files(tmp_path / night)[0]) as hdul:
        h, data = hdul[0].header, hdul[0].data
    assert data.shape == (48, 48)
    assert (h["XORGSUBF"], h["YORGSUBF"]) == (h["WINX0"], h["WINY0"])


async def test_stamps_wait_while_they_cannot_be_written_and_are_never_doubled(tmp_path):
    clock = VirtualClock()
    g = _guider(clock)
    blocker = tmp_path / "file-not-dir"
    blocker.write_text("x")
    st = GuideStamps(g, GuideStampsConfig.from_dict({"dir": str(blocker / "t2")}))
    await _run(g, clock, 1.0)
    await g.stop()
    assert await st.flush() is False
    kept = len(st.pending)
    assert kept > 0 and st.failures == 1 and st.last_error and st.written == 0
    st.config.dir = str(tmp_path / "t2")
    assert await st.flush() is True
    assert st.written == kept and not st.pending
    [night] = [d.name for d in (tmp_path / "t2").iterdir()]
    assert len(_files(tmp_path / "t2" / night)) == kept


async def test_a_restarted_guider_numbers_on_after_the_last_stamp(tmp_path):
    clock = VirtualClock()
    for _ in range(2):
        g = _guider(clock)
        st = GuideStamps(g, GuideStampsConfig.from_dict({"dir": str(tmp_path)}))
        await _run(g, clock, 0.3)
        await g.stop()
        assert await st.flush() is True
    [night] = [d.name for d in tmp_path.iterdir()]
    nums = [int(p.name.split(".")[3]) for p in _files(tmp_path / night)]
    assert nums == list(range(1, len(nums) + 1))


def test_cut_stamp_clips_to_the_window_and_reports_its_origin():
    data = np.arange(100 * 80).reshape(80, 100)  # window at detector (500, 300)
    cut, x0, y0 = cut_stamp(data, 500, 300, 550.0, 340.0, 20)
    assert cut.shape == (20, 20) and (x0, y0) == (540, 330)
    assert cut[0, 0] == data[30, 40]
    # Near the window's corner: shifted inside, still 20 x 20.
    cut, x0, y0 = cut_stamp(data, 500, 300, 501.0, 301.0, 20)
    assert cut.shape == (20, 20) and (x0, y0) == (500, 300)
    cut, x0, y0 = cut_stamp(data, 500, 300, 599.0, 379.0, 20)
    assert (x0, y0) == (580, 360) and cut[-1, -1] == data[-1, -1]
    # Bigger than the window: the whole window.
    cut, x0, y0 = cut_stamp(data, 500, 300, 550.0, 340.0, 128)
    assert cut.shape == (80, 100) and (x0, y0) == (500, 300)
    # No fiber position: the window's centre.
    cut, x0, y0 = cut_stamp(data, 500, 300, float("nan"), float("nan"), 20)
    assert (x0, y0) == (540, 330)


def test_guide_stamps_config_is_checked():
    with pytest.raises(ValueError, match="needs dir"):
        GuideStampsConfig.from_dict({})
    with pytest.raises(ValueError, match="unknown keys"):
        GuideStampsConfig.from_dict({"dir": "x", "every": 2})
    with pytest.raises(ValueError, match="size"):
        GuideStampsConfig.from_dict({"dir": "x", "size": 2})
    with pytest.raises(ValueError, match="site"):
        GuideStampsConfig.from_dict({"dir": "x", "site": {"timezone": "Mars/Olympus"}})


async def test_the_guider_service_saves_stamps_from_its_config(tmp_path):
    cfg = GuiderServiceConfig.from_dict(
        {
            "name": "t2-guider",
            "scope": "t2",
            "listen": "127.0.0.1:0",
            "port": "fau",
            "camera": {"kind": "sim"},
            "tiptilt": {"kind": "sim", "limits": [[-100, 100], [-100, 100]]},
            "calibrations": {"tiptilt": {"matrix": TT}},
            "guide": {
                "exposure": 0.02,
                "acq_exposure": 0.05,
                "acq_roi": [200, 160, 240, 160],
                "target": [321.5, 239.5],
                "plate_scale": 0.265,
                "roi_size": 64,
            },
            "sim": {"star": [323.0, 241.0], "jitter": {"rms": 0.1, "knee": 1.0, "seed": 5},
                    "tt_matrix": TT},
            "guide_stamps": {"dir": str(tmp_path / "t2"), "interval": 0.2, "site": SITE},
        }
    )  # fmt: skip
    svc = await GuiderService(cfg).start()
    try:
        g = svc.guider
        g.start()
        assert await g.wait_state(("guiding", "failed"), 30) == "guiding", g.reason
        while svc.guide_stamps.written < 5:
            await g.clock.sleep(0.1)
        assert svc.status()["guide_stamps"]["failures"] == 0
        assert g.config.guide_stamps and g.config.stamp_size == 64
    finally:
        await svc.stop()
    night = NightRule.from_site(SITE).name(datetime.now(UTC))
    assert len(_files(tmp_path / "t2" / night)) >= 5


async def test_regression_20261214_a_stop_during_a_write_writes_no_stamp_twice(
    tmp_path, monkeypatch
):
    """stop() cancels the flush loop while a worker thread is writing a batch
    (CI 2026-12-14: 37 files, 30 counted). The batch must be counted and
    taken off pending once the thread ends, not written again (under new
    numbers) by stop()'s last flush."""
    clock = RealClock()
    g = _guider(clock, roi_size=96, stamp_size=64, exposure=0.02)
    cfg = GuideStampsConfig.from_dict(
        {"dir": str(tmp_path), "size": 64, "interval": 0.2, "site": SITE}
    )
    st = GuideStamps(g, cfg)
    entered, release = threading.Event(), threading.Event()
    real = st._write

    def held_write(rows, done):
        entered.set()
        release.wait(10)
        real(rows, done)

    monkeypatch.setattr(st, "_write", held_write)
    st.start()
    try:
        await _run(g, clock, 0.5)
        assert await asyncio.to_thread(entered.wait, 10)
        stopping = asyncio.ensure_future(st.stop())  # cancels the loop mid-write
        await asyncio.sleep(0.2)
        release.set()
        await stopping
    finally:
        release.set()
        await g.stop()
    night = NightRule.from_site(SITE).name(datetime.now(UTC))
    files = _files(tmp_path / night)
    assert len(files) == st.written > 0 and st.failures == 0
    assert not list((tmp_path / night).glob("*.part"))
