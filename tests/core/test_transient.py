"""robofast.transient: which device errors are ridden through (MINERVA
2026-12-11 04:54 MST, a network blip)."""

from __future__ import annotations

import httpx
import pytest

from robofast.alpaca_client import (
    AlpacaTransportError,
    DriverException,
    InvalidOperationException,
    NotConnectedException,
)
from robofast.guider.base import GuiderError, TipTiltError
from robofast.guider.service import GuiderTimeout
from robofast.owner import DeviceError, DeviceTimeout
from robofast.transient import is_transient


def _from(outer: Exception, inner: BaseException) -> Exception:
    try:
        try:
            raise inner
        except BaseException as exc:
            raise outer from exc
    except Exception as e:
        return e


@pytest.mark.parametrize(
    "exc",
    [
        # The night's three: a PWI server's 0x502 (T1's Tracking read)...
        DriverException(
            "t1.telescope.Tracking: GET Tracking: DriverException (0x502):"
            " PWI 127.0.0.1:7101: ReadTimeout: ",
            0x502,
        ),
        # ...T2's mount offset, a TimeoutError wrapped by MountOffset...
        _from(TipTiltError("mount: TimeoutError: "), TimeoutError()),
        # ...and T4's camera.
        DeviceTimeout("camera/1@127.0.0.1:7154 GET ImageReady: no answer within 10.0 s"),
        TimeoutError(),
        ConnectionResetError(104, "Connection reset by peer"),
        AlpacaTransportError("GET Tracking: ConnectError: refused"),
        httpx.ReadTimeout("timed out"),
        GuiderTimeout("guider GET /status: ReadTimeout"),
        _from(GuiderError("guider t2: status unanswered 3 times"), GuiderTimeout("x")),
        _from(DeviceError("t1.telescope.Tracking: ReadTimeout"), httpx.ReadTimeout("x")),
    ],
)
def test_timeouts_and_transport_errors_are_transient(exc):
    assert is_transient(exc)


@pytest.mark.parametrize(
    "exc",
    [
        DeviceError("t1 stopped tracking"),
        DriverException("motor fault", 0x500),
        InvalidOperationException("parked"),
        NotConnectedException("not connected"),
        TipTiltError("serial port gone"),
        GuiderError("guider t2: failed: star lost 4 times"),
        ValueError("bad"),
    ],
)
def test_definite_errors_are_not(exc):
    assert not is_transient(exc)


def test_only_an_explicit_cause_counts():
    """A definite error raised while a timeout was being handled (its
    implicit context) is still definite."""
    try:
        try:
            raise TimeoutError
        except TimeoutError:
            raise DeviceError("motor fault")  # noqa: B904
    except DeviceError as e:
        assert e.__context__ is not None
        assert not is_transient(e)
