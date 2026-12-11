"""A supervisor restart keeps the continuous-safe time (onsky 2026-12-11).

Every supervisor restart on the 2026-12-10 night imposed a fresh 20-minute
reopen hold under a clear sky, because the safe-since time lived only in
memory. Legacy started with ``lastClose = now - 1 day`` (no hold). Now the
time is kept in a small file and restored when the last safe reading is
recent; after a longer gap the full hold applies again.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

pytestmark = pytest.mark.virtual_time


async def _open(rig, timeout=5):
    lease = await asyncio.wait_for(rig.supervisor.request_open("test"), timeout)
    await asyncio.wait_for(lease.wait_open(), timeout)
    return lease


def _write(path, safe_for, last_ago):
    wall = time.time()
    path.write_text(json.dumps({"safe_since": wall - safe_for, "last_safe": wall - last_ago}))


async def test_regression_20261211_a_quick_restart_keeps_the_safe_time(make_rig, tmp_path):
    path = tmp_path / "aqawan.safe.json"
    _write(path, safe_for=3600, last_ago=10)
    rig = make_rig(
        safety=dict(safe_since_restore_gap=120.0, reopen_hold=1200), safe_since_file=path
    )
    t0 = time.monotonic()
    await rig.start(sequencer=False)
    await _open(rig)
    assert time.monotonic() - t0 < 60
    ev = rig.timeline.first_event("weather_safe")
    assert ev.detail["restored_safe_for"] >= 3600


async def test_a_long_gap_restores_nothing(make_rig, tmp_path):
    path = tmp_path / "aqawan.safe.json"
    _write(path, safe_for=3600, last_ago=600)
    rig = make_rig(safety=dict(safe_since_restore_gap=120.0, reopen_hold=3.0), safe_since_file=path)
    t0 = time.monotonic()
    await rig.start(sequencer=False)
    await _open(rig, timeout=10)
    assert time.monotonic() - t0 >= 3.0
    assert "restored_safe_for" not in rig.timeline.first_event("weather_safe").detail


async def test_the_file_follows_the_weather(make_rig, tmp_path):
    path = tmp_path / "sub" / "aqawan.safe.json"
    rig = make_rig(safety=dict(safe_since_restore_gap=120.0, reopen_hold=0.5), safe_since_file=path)
    await rig.start(sequencer=False)
    for _ in range(100):
        if path.exists():
            break
        await asyncio.sleep(0.1)
    data = json.loads(path.read_text())
    assert data["safe_since"] <= data["last_safe"] <= time.time() + 1
    rig.weather.set_safe(False)
    for _ in range(100):
        if json.loads(path.read_text())["safe_since"] is None:
            break
        await asyncio.sleep(0.1)
    assert json.loads(path.read_text()) == {"safe_since": None, "last_safe": None}


async def test_an_unusable_file_means_the_full_hold(make_rig, tmp_path):
    path = tmp_path / "aqawan.safe.json"
    path.write_text("not json")
    rig = make_rig(safety=dict(safe_since_restore_gap=120.0, reopen_hold=2.0), safe_since_file=path)
    t0 = time.monotonic()
    await rig.start(sequencer=False)
    await _open(rig, timeout=10)
    assert time.monotonic() - t0 >= 2.0


async def test_off_by_default_so_a_shared_file_is_ignored(make_rig, tmp_path):
    """Off unless the site sets safe_since_restore_gap: test supervisors (and
    parallel CI workers) share the default mode file's directory and must
    not inherit each other's safe time (fast tier, 2026-12-11)."""
    path = tmp_path / "enclosure.safe.json"
    _write(path, safe_for=3600, last_ago=5)
    rig = make_rig(safety=dict(reopen_hold=3.0), safe_since_file=path)
    t0 = time.monotonic()
    await rig.start(sequencer=False)
    await _open(rig, timeout=10)
    assert time.monotonic() - t0 >= 3.0
    assert "restored_safe_for" not in rig.timeline.first_event("weather_safe").detail
    assert json.loads(path.read_text())["last_safe"] < time.time() - 4  # not written either
