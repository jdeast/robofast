"""Transient device errors: the ones worth riding through.

A device or network that stops answering for a few seconds (MINERVA
2026-12-11 04:54 MST: every service behind the old gateway's tunnels timed
out for ~30 s) raises timeouts and transport errors; a device that answers
with a definite error (a driver fault, "not tracking", a refusal) does not.
:func:`is_transient` tells them apart, for the guider loop's
``device_grace`` (docs/guider.md) and the sequencer's ``spectrum_grace``
(docs/rv_night.md, "Riding through a blip").

Transient, anywhere in the exception's ``raise ... from`` chain:

* a timeout (``TimeoutError``, which includes ``asyncio.TimeoutError``;
  :class:`~robofast.owner.DeviceTimeout`; the guider service's
  ``GuiderTimeout``);
* a transport error (``ConnectionError``;
  :class:`~robofast.alpaca_client.AlpacaTransportError`; any
  ``httpx.TransportError``);
* an Alpaca ``0x502``: the code robofast's device servers (PWI, PDU, PAC,
  ...) answer when *their* device did not answer in time.
"""

from __future__ import annotations

#: The Alpaca error number robofast's device servers answer for "the
#: device behind me timed out" (pwi_server.PWI_TIMEOUT and the others).
SERVER_TIMEOUT = 0x502


def _transient_one(exc: BaseException) -> bool:
    from robofast.alpaca_client import AlpacaError, AlpacaTransportError
    from robofast.owner import DeviceTimeout

    if isinstance(exc, TimeoutError | ConnectionError | DeviceTimeout | AlpacaTransportError):
        return True
    if isinstance(exc, AlpacaError) and exc.number == SERVER_TIMEOUT:
        return True
    if type(exc).__name__ == "GuiderTimeout":  # robofast.guider.service (no import cycle)
        return True
    try:
        import httpx
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, httpx.TransportError)


def is_transient(exc: BaseException) -> bool:
    """Whether ``exc`` (or an exception it was raised from) is a timeout or
    a transport error: a device or link that may answer again."""
    seen: set[int] = set()
    e: BaseException | None = exc
    while e is not None and id(e) not in seen and len(seen) < 16:
        seen.add(id(e))
        if _transient_one(e):
            return True
        e = e.__cause__  # explicit causes only: not whatever was being handled
    return False
