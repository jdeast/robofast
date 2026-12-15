"""The Aqawan PAC protocol client against the PAC simulator (fast tier)."""

from __future__ import annotations

import asyncio
import socket
import time

import pytest

from robofast.devices.aqawan_pac import (
    COMMANDS,
    HardwareNotAllowed,
    PACClient,
    PACError,
    PACPreempted,
    PACProtocolError,
    PACRefused,
    PACTimeout,
    TelnetFilter,
    check_pac_address,
    check_success,
    parse_status,
    split_reply,
)
from robofast.devices.aqawan_sim import AqawanSim

#: A documentation address (RFC 5737): never routed, never connected to here.
NOT_LOOPBACK = "192.0.2.1"
FAST = dict(connect_timeout=1.0, command_timeout=2.0, resend_after=0.15, idle_end=0.1)


@pytest.fixture
def make_sim():
    sims: list[AqawanSim] = []

    def build(**kw) -> AqawanSim:
        kw = {"open_time": 0.3, "close_time": 0.3, "settle": 0.05, **kw}
        sim = AqawanSim(**kw).start()
        sims.append(sim)
        return sim

    yield build
    for s in sims:
        s.stop()


def client(sim: AqawanSim, **kw) -> PACClient:
    return PACClient("127.0.0.1", sim.port, **{**FAST, **kw})


#: The legacy driver's guessed PAC (a terminal-type first line, then a settle
#: time that drops commands), for the tests of the client's re-send logic; the
#: real PAC (the simulator's default) has none of it.
LEGACY_GUESS = dict(terminal_type_line=True, prompt=True, negotiate=True, terminator="\r\n")


def legacy_client(sim: AqawanSim, **kw) -> PACClient:
    return client(sim, terminal_type=b"vt100", **kw)


async def test_status_is_parsed_into_typed_values(make_sim):
    sim = make_sim()
    c = client(sim)
    st = await c.status()
    assert st.shutters == ("CLOSED", "CLOSED")
    assert st.fault is False and st.error is False and st.lights_on is True
    assert st.entry_door1 == "CLOSED" and st.op_mode == "AUTO"
    assert isinstance(st.uptime, float) and st.temperatures["EnclTemp"] == 12.0
    assert st.heartbeat == 0  # expired at power-on
    # The real PAC: one line, one reply; nothing dropped or re-sent.
    assert sim.dropped == 0 and c.resends == 0


async def test_legacy_timing_one_resend(make_sim):
    """With the legacy 0.5 s re-send and a 0.3 s settle, a command costs ~0.5 s."""
    sim = make_sim(settle=0.3, **LEGACY_GUESS)
    c = PACClient("127.0.0.1", sim.port, terminal_type=b"vt100", resend_after=0.5)
    t0 = time.monotonic()
    await c.status()
    assert 0.45 < time.monotonic() - t0 < 1.5
    assert c.resends == 1 and sim.dropped == 1


async def test_every_allowed_command_gets_a_reply(make_sim):
    sim = make_sim(settle=0.0)
    sim.heartbeat()
    c = client(sim)
    for command in sorted(COMMANDS):
        reply = await c.command(command)
        assert reply, command
        if command not in ("STATUS", "GET_ERRORS", "GET_FAULTS"):
            assert check_success(command, reply) == reply
    assert set(sim.commands()) == COMMANDS


async def test_command_outside_the_allowlist_is_never_sent(make_sim):
    sim = make_sim()
    c = client(sim)
    for bad in ("SIM FAULT", "OPEN_SHUTTER_3", "status", "STATUS\r\nOPEN_SHUTTERS"):
        with pytest.raises(ValueError):
            await c.command(bad)
    assert sim.commands() == [] and c.exchanges == 0


async def test_refusals_carry_the_pac_reason(make_sim):
    sim = make_sim()
    c = client(sim)
    with pytest.raises(PACRefused, match="Heartbeat timer expired") as info:
        await c.action("OPEN_SHUTTER_1")
    assert info.value.reason == "Heartbeat timer expired"
    await c.action("HEARTBEAT")
    sim.set_fault("Estop active", clearable=False)
    with pytest.raises(PACRefused, match="Estop active"):
        await c.action("OPEN_SHUTTERS")
    with pytest.raises(PACRefused, match="Estop active"):
        await c.action("CLEAR_FAULTS")
    sim.set_fault(None)
    sim.set_op_mode("MANUAL")
    with pytest.raises(PACRefused, match="not in AUTO"):
        await c.action("CLOSE_SEQUENTIAL")


async def test_open_close_and_heartbeat_watchdog(make_sim):
    sim = make_sim(heartbeat_timeout=1.5)
    c = client(sim)
    await c.action("HEARTBEAT")
    await c.action("OPEN_SHUTTER_1")
    assert (await c.status()).shutter1 == "OPENING"
    await asyncio.sleep(0.4)
    assert (await c.status()).shutter1 == "OPEN"
    # No more heartbeats: the PAC closes by itself.
    t0 = time.monotonic()
    while not sim.closed():
        assert time.monotonic() - t0 < 2.5
        await asyncio.sleep(0.02)
    assert sim.watchdog_trips == 1
    with pytest.raises(PACRefused, match="Heartbeat"):
        await c.action("OPEN_SHUTTER_2")


async def test_close_sequential_closes_one_then_the_other(make_sim):
    sim = make_sim(close_order=(2, 1), heartbeat_timeout=None)
    c = client(sim)
    await c.action("OPEN_SHUTTERS")
    await asyncio.sleep(0.4)
    await c.action("CLOSE_SEQUENTIAL")
    assert sim.shutter_states() == ("OPEN", "CLOSING")
    await asyncio.sleep(0.4)
    assert sim.shutter_states() == ("CLOSING", "CLOSED")
    await asyncio.sleep(0.3)
    assert sim.closed()


async def test_garbled_status_is_a_protocol_error(make_sim):
    sim = make_sim()
    sim.set_mode("garble")
    with pytest.raises(PACProtocolError, match="missing"):
        await client(sim).status()


async def test_hung_pac_times_out(make_sim):
    sim = make_sim()
    sim.set_mode("hang")
    c = client(sim, command_timeout=0.8)
    t0 = time.monotonic()
    with pytest.raises(PACTimeout):
        await c.status()
    assert time.monotonic() - t0 < 1.2
    sim.set_mode("ok")
    assert (await c.status()).shutter1 == "CLOSED"  # recovers


async def test_slow_pac_beyond_the_deadline_times_out(make_sim):
    sim = make_sim(slow_delay=1.0)
    sim.set_mode("slow")
    with pytest.raises(PACTimeout):
        await client(sim, command_timeout=0.6).status()


async def test_pac_that_hangs_up_is_an_error(make_sim):
    sim = make_sim()
    sim.set_mode("silent")
    t0 = time.monotonic()
    with pytest.raises(PACError):
        await client(sim).status()
    assert time.monotonic() - t0 < 1.0


async def test_nothing_listening_is_an_error():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(PACError, match="cannot connect"):
        await PACClient("127.0.0.1", port, **FAST).status()


async def test_resends_are_bounded(make_sim):
    """A PAC that drops everything: max_attempts sends, then a timeout."""
    sim = make_sim(settle=10.0, **LEGACY_GUESS)
    c = legacy_client(sim, resend_after=0.1, max_attempts=3, command_timeout=3.0)
    t0 = time.monotonic()
    with pytest.raises(PACTimeout, match="after 3 attempts"):
        await c.command("HEARTBEAT")
    assert time.monotonic() - t0 < 1.0
    assert sim.dropped == 3 and sim.commands() == []


async def test_reset_pac_is_never_resent(make_sim):
    """RESET_PAC is not idempotent: one send, even when nothing comes back."""
    sim = make_sim(settle=10.0, **LEGACY_GUESS)
    c = legacy_client(sim, resend_after=0.1, max_attempts=3, command_timeout=3.0)
    with pytest.raises(PACTimeout, match="after 1 attempts"):
        await c.command("RESET_PAC")
    assert sim.dropped == 1 and c.resends == 0


async def test_resent_open_is_harmless(make_sim):
    """A slow PAC gets OPEN_SHUTTER_1 twice; the second changes nothing: the
    shutter opens once, on its original schedule."""
    sim = make_sim(settle=0.0, slow_delay=0.5, open_time=0.6, heartbeat_timeout=None)
    c = client(sim, resend_after=0.2, max_attempts=3, command_timeout=3.0)
    sim.set_mode("slow")
    t0 = time.monotonic()
    assert "Success=TRUE" in await c.action("OPEN_SHUTTER_1")
    assert c.resends == 2
    while sim.commands().count("OPEN_SHUTTER_1") < 2:  # the duplicate lands late
        assert time.monotonic() - t0 < 2.0
        await asyncio.sleep(0.02)
    sim.set_mode("ok")
    first, dup = [t for t, cmd in sim.log if cmd == "OPEN_SHUTTER_1"][:2]
    assert dup - first >= 0.4
    assert sim.shutter_states()[0] in ("OPENING", "OPEN")
    while sim.shutter_states()[0] != "OPEN":
        await asyncio.sleep(0.02)
    # Opened 0.6 s after the *first* command; restarted by the duplicate
    # it would take 0.6 s from that, i.e. >= 1.0 s from the first.
    assert time.monotonic() - first < 0.6 + 0.25


@pytest.mark.parametrize(
    "quirks",
    [dict(prompt=False), dict(echo=True), dict(negotiate=False), dict(settle=0.0)],
    ids=["no-prompt", "echo", "no-negotiation", "no-settle"],
)
async def test_protocol_variants(make_sim, quirks):
    sim = make_sim(**quirks)
    c = client(sim)
    assert (await c.status()).shutters == ("CLOSED", "CLOSED")
    assert check_success("HEARTBEAT", await c.command("HEARTBEAT"))


async def test_close_preempts_a_routine_exchange(make_sim):
    sim = make_sim(slow_delay=1.5, heartbeat_timeout=None)
    c = client(sim, command_timeout=5.0)
    sim.set_mode("slow")
    status = asyncio.create_task(c.status())
    await asyncio.sleep(0.3)
    sim.set_mode("ok")
    t0 = time.monotonic()
    reply = await c.action("CLOSE_SEQUENTIAL")
    assert "Success=TRUE" in reply and time.monotonic() - t0 < 1.0
    with pytest.raises(PACPreempted):
        await status


async def test_regression_20261211_the_heartbeat_goes_before_routine_traffic(make_sim):
    # onsky 2026-12-11: on Aqawan 1's slower PAC the heartbeat waited
    # behind the routine CLEAR_FAULTS and the supervisor's reads, timed out
    # unsent, and the PAC's heartbeat timer closed a shutter. Now it goes
    # before every command still waiting (the one in flight finishes).
    sim = make_sim(slow_delay=0.5, heartbeat_timeout=None)
    c = client(sim, command_timeout=6.0, resend_after=2.0)
    sim.set_mode("slow")
    done: list[str] = []

    async def run(cmd: str) -> None:
        await c.command(cmd)
        done.append(cmd)

    inflight = asyncio.create_task(run("STATUS"))
    await asyncio.sleep(0.1)
    waiting = [
        asyncio.create_task(run(cmd)) for cmd in ("GET_ERRORS", "CLEAR_FAULTS", "GET_FAULTS")
    ]
    await asyncio.sleep(0.05)
    await run("HEARTBEAT")
    await asyncio.gather(inflight, *waiting)
    assert done[:2] == ["STATUS", "HEARTBEAT"]
    assert sorted(done[2:]) == ["CLEAR_FAULTS", "GET_ERRORS", "GET_FAULTS"]


async def test_the_heartbeat_pre_empts_nothing(make_sim):
    sim = make_sim(slow_delay=0.6, heartbeat_timeout=None)
    c = client(sim, command_timeout=4.0, resend_after=2.0)
    sim.set_mode("slow")
    opening = asyncio.create_task(c.command("STATUS"))
    await asyncio.sleep(0.2)
    beat = asyncio.create_task(c.command("HEARTBEAT"))
    await asyncio.sleep(0.05)
    sim.set_mode("ok")
    assert await opening  # the STATUS in flight is not pre-empted
    assert check_success("HEARTBEAT", await beat)


# -- pure functions ---------------------------------------------------------------


def test_split_reply():
    assert split_reply("", "STATUS") == (None, False)
    assert split_reply("\r\n#>", "STATUS") == (None, False)  # a bare prompt
    assert split_reply("\r\n#>STATUS\r\nA=1, B=2\r\n\r\n#>", "STATUS") == ("A=1, B=2", True)
    assert split_reply("vt100\r\nSuccess=TRUE\r\n", "HEARTBEAT") == ("Success=TRUE", False)


def test_telnet_filter_refuses_options():
    f = TelnetFilter()
    assert f.feed(bytes([255, 253, 24]) + b"ab" + bytes([255, 255])) == b"ab\xff"
    assert bytes(f.replies) == bytes([255, 252, 24])  # DO TTYPE -> WONT TTYPE
    f = TelnetFilter()
    assert f.feed(bytes([255, 250, 24, 1, 255, 240]) + b"x") == b"x"


def test_parse_status_rejects_incomplete_or_malformed():
    sim = AqawanSim()
    text = sim.status_text(time.monotonic())
    assert parse_status(text).shutters == ("CLOSED", "CLOSED")
    with pytest.raises(PACProtocolError, match="missing"):
        parse_status(text[: len(text) // 2])
    with pytest.raises(PACProtocolError, match="Fault"):
        parse_status(text.replace("Fault=FALSE", "Fault=MAYBE"))
    with pytest.raises(PACProtocolError, match="EnclTemp"):
        parse_status(text.replace("EnclTemp=12.0", "EnclTemp=warm"))
    # An unknown shutter string parses (the server maps it to an error).
    assert parse_status(text.replace("Shutter1=CLOSED", "Shutter1=STUCK")).shutter1 == "STUCK"


def test_check_success():
    assert check_success("X", "Success=TRUE") == "Success=TRUE"
    with pytest.raises(PACRefused, match="Estop active"):
        check_success("X", "Success=FALSE, Estop active")
    with pytest.raises(PACProtocolError):
        check_success("X", "Shutter1=OP")


def test_hardware_addresses_are_refused_by_default(make_sim):
    sim = make_sim()
    assert check_pac_address("127.0.0.1", sim.port, allow_hardware=False) == "127.0.0.1"
    with pytest.raises(HardwareNotAllowed, match="not loopback"):
        check_pac_address(NOT_LOOPBACK, 22004, allow_hardware=False)
    # Allowed only when the caller says so (no connection is made here).
    assert check_pac_address(NOT_LOOPBACK, 22004, allow_hardware=True) == NOT_LOOPBACK
    with pytest.raises(HardwareNotAllowed):
        PACClient(NOT_LOOPBACK, 22004)
    with pytest.raises(ValueError):
        PACClient("localhost", 22004)  # an IP literal only: resolve and check first
    with pytest.raises(ValueError):
        AqawanSim(NOT_LOOPBACK)


# -- MINERVA's real PACs (2026-12-04) ---------------------------------------------

#: Replies recorded from the real Aqawan 1 PAC (firmware R9.1b), byte for byte:
#: no prompt, no terminator, every reply timestamped by the PAC's clock.
REAL_VT100 = "Success=FALSE, Unknown command 2026/12/04,21:07:22"
REAL_STATUS = (
    "Timestamp=2026/12/04,21:07:23, SWVersion=7, FWVersion=R9.1b, ICDVersion=1.1, "
    "SystemUpTime=762189, Shutter1=CLOSED, Shutter2=CLOSED, EnclOpMode=AUTO, Error=TRUE, "
    "Fault=TRUE, PendantStowed=FALSE, LightsOn=FALSE, WallFanOpMode=AUTO, OTAblowerOpMode=AUTO, "
    "StormLocked=FALSE, FenceClosed=FALSE, TrapKeyOn=TRUE, GoFastOn=FALSE, PoleFanExhaustTach=11, "
    "PanelFanTach=92, PanelFanCtrlVmax=10, EntryDoor1=CLOSED, EntryDoor2=CLOSED, PanelDoor=CLOSED, "
    "EnclTemp=10.2, EnclHumidity=64.8, EnclIntakeTemp=7.6, EnclExhaustTemp=6.4, "
    "PanelExhaustTemp=8.7, UltimateClosed=FALSE, 24VPSU_OK=TRUE, Heartbeat=0"
)
REAL_GET_FAULTS = "Success=TRUE 2026/12/04,21:07:43, Estop 2026/11/26,01:24:20"


def test_the_real_status_reply_parses():
    st = parse_status(REAL_STATUS)
    assert st.shutters == ("CLOSED", "CLOSED") and st.fault is True and st.error is True
    assert st.heartbeat == 0 and st.lights_on is False


def test_a_real_refusal_reason_loses_the_pac_timestamp():
    with pytest.raises(PACRefused) as info:
        check_success("vt100", REAL_VT100)
    assert info.value.reason == "Unknown command"
    assert check_success("GET_FAULTS", REAL_GET_FAULTS) == REAL_GET_FAULTS


def test_the_vt100_reply_was_taken_for_the_status_reply():
    """The 2026-11-27 failure: the client wrote vt100 then STATUS, and the real
    PAC's answer to vt100 ('Unknown command') was parsed as the STATUS reply."""
    text = REAL_VT100 + REAL_STATUS  # no terminators on the real wire
    assert split_reply(text, "STATUS")[0].startswith("Success=FALSE")
    assert split_reply(REAL_VT100 + "\n", "STATUS", skip_unknown=True) == (None, False)


async def test_status_from_a_real_pac(make_sim):
    """The simulator's default is the real PAC; the client sends no vt100 line."""
    sim = make_sim()
    c = client(sim)
    st = await c.status()
    assert st.shutters == ("CLOSED", "CLOSED") and "Timestamp" in st.raw
    assert sim.commands() == ["STATUS"]  # no 'vt100' reached the PAC
    assert c.resends == 0


async def test_a_legacy_style_client_still_gets_the_status(make_sim):
    """With terminal_type set (legacy's habit), the PAC's 'Unknown command' for
    it is skipped, not taken for the command's reply."""
    sim = make_sim()
    c = legacy_client(sim)
    st = await c.status()
    assert st.shutters == ("CLOSED", "CLOSED")


# -- one session at a time (n20261213: the A2 PAC hung) ------------------------------


async def test_regression_20261213_a_timed_out_command_keeps_the_pac_to_itself(make_sim):
    """The A2 PAC stopped answering after slow replies: each timed-out
    command was dropped mid-reply and the next one connected at once, so
    the PAC had two sessions. Now the caller still times out on time, but
    the exchange runs on and the next command waits for it."""
    sim = make_sim(slow_delay=1.0, heartbeat_timeout=None)
    c = client(sim, command_timeout=0.4, max_attempts=1, resend_after=5.0)
    sim.set_mode("slow")
    t0 = time.monotonic()
    with pytest.raises(PACTimeout):
        await c.status()
    assert time.monotonic() - t0 < 0.6
    sim.set_mode("ok")
    st = await c.status(timeout=3.0)
    assert st.shutter1 == "CLOSED"
    assert sim.max_sessions == 1
    assert time.monotonic() - t0 >= 0.9  # after the slow reply


async def test_exchanges_are_spaced_by_min_gap(make_sim):
    sim = make_sim(heartbeat_timeout=None)
    c = client(sim, min_gap=0.3)
    for _ in range(3):
        await c.status()
    gaps = [b - a for a, b in zip(sim.session_starts, sim.session_starts[1:], strict=False)]
    assert len(gaps) == 2 and min(gaps) >= 0.3


async def test_a_close_waits_urgent_wait_before_cutting_a_command_off(make_sim):
    sim = make_sim(slow_delay=1.5, heartbeat_timeout=None)
    c = client(sim, command_timeout=5.0, urgent_wait=0.5, max_attempts=1, resend_after=5.0)
    sim.set_mode("slow")
    status = asyncio.create_task(c.status())
    await asyncio.sleep(0.1)
    sim.set_mode("ok")
    t0 = time.monotonic()
    reply = await c.action("CLOSE_SEQUENTIAL")
    assert "Success=TRUE" in reply
    assert 0.3 <= time.monotonic() - t0 < 1.4  # waited, then cut it off
    with pytest.raises(PACPreempted):
        await status
    # Cutting a command off can overlap the PAC's end of it with the close:
    # the one exception to one session at a time, and only after urgent_wait.
    assert sim.max_sessions <= 2


async def test_a_quick_command_finishes_before_a_close(make_sim):
    sim = make_sim(heartbeat_timeout=None)
    c = client(sim, urgent_wait=2.0)
    status = asyncio.create_task(c.status())
    await asyncio.sleep(0)
    assert "Success=TRUE" in await c.action("CLOSE_SEQUENTIAL")
    assert (await status).shutter1 in ("CLOSED", "CLOSING")


async def test_a_silent_reply_waits_for_the_reply_window(make_sim):
    sim = make_sim(heartbeat_timeout=None)
    c = client(sim, reply_window=0.6)
    t0 = time.monotonic()
    assert (await c.status()).shutter1 == "CLOSED"
    assert time.monotonic() - t0 >= 0.6


async def test_close_stops_an_exchange_left_running(make_sim):
    sim = make_sim(heartbeat_timeout=None)
    sim.set_mode("hang")
    c = client(sim, command_timeout=0.3)
    with pytest.raises(PACTimeout):
        await c.status()
    assert c._pending
    await c.close()
    assert not c._pending


async def test_regression_20261214_an_urgent_deadline_starts_with_its_own_exchange(make_sim):
    """2026-12-14 21:32: a final CLOSE_SEQUENTIAL was reported failed "no
    complete reply within 4.0 s" though the PAC took it 0.18 s late: 3 s of
    the 4 s had gone on waiting (urgent_wait) for a slow STATUS. An urgent
    command's command_timeout now starts when its own exchange starts."""
    sim = make_sim(slow_delay=0.7, heartbeat_timeout=None)
    c = client(sim, command_timeout=1.2, urgent_wait=0.8, max_attempts=1, resend_after=5.0)
    sim.set_mode("slow")  # the STATUS in flight and the close itself are slow
    status = asyncio.create_task(c.status())
    await asyncio.sleep(0.1)
    t0 = time.monotonic()
    reply = await c.action("CLOSE_SEQUENTIAL")
    assert "Success=TRUE" in reply
    assert time.monotonic() - t0 > 1.2  # longer than command_timeout in all
    with pytest.raises(PACPreempted):
        await status


async def test_an_urgent_command_still_bounds_its_wait_for_the_line(make_sim):
    """The wait for the line has its own bound: a routine exchange that
    cannot be cut off (here, the lock held by hand) times the close out."""
    sim = make_sim(heartbeat_timeout=None)
    c = client(sim, command_timeout=1.0, urgent_wait=0.2, connect_timeout=0.3)
    await c._lock.acquire()
    try:
        t0 = time.monotonic()
        with pytest.raises(PACTimeout, match="line not free"):
            await c.action("CLOSE_SEQUENTIAL")
        assert time.monotonic() - t0 < 0.2 + 0.3 + 1.0 + 0.5
    finally:
        c._lock.release()
