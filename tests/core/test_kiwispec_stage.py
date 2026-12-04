"""The KiwiSpec service and the iodine stage (MINERVA dry run 2026-12-04):

* through the legacy ``spectrograph_server.py``, a stage that does not
  answer is never sent a move: the legacy server's ``i2stage_move`` reads
  the stage outside its error handling, so a move to a disconnected stage
  kills its listener (on 2026-12-04 13:11 UTC, after two hours of
  ``i2stage_get_pos`` ``fail``, a calibration's ``i2stage_move`` did);
* ``stage_fixed``: a stage that is not driven at all (JDE, for a night with
  the stage dead): no stage command, no stage reading, only frames whose
  iodine position is the fixed one, ``UNKNOWN`` stage keys and ``I2FIXED``
  in the header (docs/kiwispec.md, "A fixed iodine stage").
"""

from __future__ import annotations

import httpx
import pytest

from robofast.devices.kiwispec_client import KiwiSpecError
from robofast.devices.kiwispec_service import KiwiSpecConfig, KiwiSpecServer
from robofast.devices.kiwispec_sim import KiwiSpecSim, SimConfig
from robofast.testing.checks import wait_until
from tests.core.test_kiwispec import FAST, run_job, service_config, spec_client

STAGE_COMMANDS = {"i2stage_get_pos", "i2stage_move", "i2stage_movef", "i2stage_home"}


@pytest.fixture
async def sim():
    s = await KiwiSpecSim(SimConfig(**FAST)).start()
    yield s
    await s.stop()


async def serve(sim, **over):
    cfg = service_config(sim, flux_source="none", **over)
    return await KiwiSpecServer(cfg).start(status_loop=False)


DARK = {"kind": "dark", "exptime": 0.1, "object": "d"}


@pytest.mark.parametrize("read_first", [True, False], ids=["after_a_refresh", "first_job"])
async def test_no_move_is_sent_to_a_stage_that_does_not_answer(sim, read_first):
    """2026-12-04: the stage had been answering ``fail`` for two hours when a
    calibration job's ``i2stage_move`` killed the legacy server. Now the job
    fails cleanly, nothing moves, and the server lives on."""
    sim.stage_connected = False  # i2stage_get_pos answers 'fail'
    service = await serve(sim)
    try:
        async with httpx.AsyncClient(base_url=service.url, timeout=20) as http:
            if read_first:
                st = (await http.get("/status", params={"refresh": 1})).json()
                assert any(a.startswith("stage:") for a in st["alarms"])
            job = await run_job(http, "/expose", DARK)
            assert job["state"] == "failed", job
            assert "iodine stage not answering; not moving it" in job["error"]
            assert "the legacy server dies on a move to a disconnected stage" in job["error"]
            assert "i2stage_move" not in sim.commands
            assert "i2stage_connect" not in sim.commands  # it power-cycles the outlet
            # The stage's alarm says why; the server still answers.
            st = (await http.get("/status", params={"refresh": 1})).json()
            assert any(a.startswith("stage:") for a in st["alarms"])
            assert st["readings"]["heater_temp"]["error"] is None
            assert sim._spec_server is not None
            # Connected again (by a person): frames are taken.
            sim.stage_connected = True
            job = await run_job(http, "/expose", DARK)
            assert job["state"] == "done", job
            assert job["results"][0]["iodine"]["name"] == "in"
            assert "i2stage_move" in sim.commands
            assert "i2stage_connect" not in sim.commands
    finally:
        await service.stop()


async def test_the_crash_it_prevents_is_real_in_the_simulator(sim):
    """The legacy-server simulator dies as the real one does on a move to a
    disconnected stage (so the test above has teeth)."""
    sim.stage_connected = False
    with pytest.raises(KiwiSpecError):  # no reply: the listener died
        await spec_client(sim).stage_move("in")
    await wait_until(lambda: sim.crashed, 3.0, what="the listener died")


def test_stage_fixed_config():
    cfg = KiwiSpecConfig.from_dict(
        {"spectrograph": {"host": "h"}, "camera": {"host": "h"}, "telescopes": ["T1"]}
        | {"stage_fixed": "in"}
    )
    assert cfg.stage_fixed == "in"
    with pytest.raises(ValueError, match="stage_fixed: one of the stage's named positions"):
        KiwiSpecConfig.from_dict(
            {"spectrograph": {"host": "h"}, "camera": {"host": "h"}, "telescopes": ["T1"]}
            | {"stage_fixed": "halfway"}
        )


async def test_a_fixed_stage_is_never_read_or_moved(sim):
    sim.stage_connected = False  # the stage is dead: it does not matter
    service = await serve(sim, stage_fixed="in")
    try:
        async with httpx.AsyncClient(base_url=service.url, timeout=20) as http:
            st = (await http.get("/status", params={"refresh": 1})).json()
            assert "stage" not in st["readings"]
            assert not [a for a in st["alarms"] if "stage" in a]
            assert st["stage_fixed"] == "in"
            # Biases and darks (iodine in), and science asking for "in".
            job = await run_job(http, "/expose", DARK)
            assert job["state"] == "done", job
            res = job["results"][0]
            assert res["iodine"] == {"requested": "in", "mm": None, "name": None, "fixed": "in"}
            assert any("assumed fixed at 'in'" in w for w in res["warnings"])
            header = sim.files[res["file"]]["header"]
            assert header["I2POSAF"][0] == "UNKNOWN"
            assert header["I2POSAS"][0] == "UNKNOWN"
            assert header["I2POSSS"][0] == "in"
            assert header["I2FIXED"][0] == "in"
            assert "assumed" in header["I2FIXED"][1]
            body = {"kind": "science", "exptime": 0.2, "object": "HD1", "telescopes": ["T1"]}
            job = await run_job(http, "/expose", {**body, "iodine": "in"})
            assert job["state"] == "done", job
            # Another position: refused, with a clear message.
            job = await run_job(http, "/expose", {**body, "iodine": "out"})
            assert job["state"] == "failed", job
            assert "the iodine stage is fixed at 'in' (stage_fixed)" in job["error"]
            r = await http.post("/configure", json={"iodine": "out"})
            assert r.status_code >= 400 and "fixed at 'in'" in r.text
            r = await http.post("/configure", json={"iodine": "in"})
            assert r.status_code == 200, r.text
            assert r.json()["stage_fixed"] == "in"
            st = (await http.get("/status", params={"refresh": 1})).json()
            assert not [a for a in st["alarms"] if "stage" in a]
        assert not set(sim.commands) & (STAGE_COMMANDS | {"i2stage_connect"})
    finally:
        await service.stop()
