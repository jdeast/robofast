"""robofast-pwi-daily: restart PWI once a day, by day, with the mount parked.

PWI2 keeps its own clock from the PC's millisecond tick counter, and that
counter wraps every 2^32 ms (49.7 days): MINERVA T1's PWI2 fell exactly
2^32 ms behind on 2026-12-15 and slewed to the wrong sky. MINERVA also
restarted its PCs every afternoon for years. This restarts PWI (not the PC)
on every telescope of an enclosure that has a ``restart`` hook in its
telescope ladder, through that ladder's own rungs (robofast/recovery.py):

1. ``restart``: the hook, its settle, a reconnect, ``MountConnect`` and
   ``MotorsEnable`` as needed;
2. ``home``: only if the mount is no longer homed (a restarted PWI2 often
   is not); it unparks, homes and parks again;

then parks the mount if it is not parked, and reports PWI's clock against
this host (the PWI server's ``clock_offset_s``).

It refuses, touching nothing, unless the Sun is above ``--min-sun-alt``
(default 0), the enclosure's dome reports its shutter closed, and the
telescope reports itself parked (or, its PWI server restarted since it
parked, stands still at its park position: the server's ``Status``
``at_park_position`` with ``park_state`` "unknown"): a telescope that is
observing, or a roof that is open, is never disturbed.

::

    python -m robofast.pwi_daily --config ENCLOSURE.json [--telescope t4 ...]
        [--min-sun-alt 0] [--check] [--log FILE]

``--check`` runs the guards only. Exit status: 0 every telescope restarted
and parked with its clock right (or none to restart), 1 one failed, 2 the
guards refused (nothing done).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from robofast.alpaca_client import AlpacaDevice
from robofast.config import load_config
from robofast.owner import DeviceOwner
from robofast.recovery import DevicePolicy, RecoveryLadder
from robofast.timeline import Timeline
from robofast.when import site_from_config, sun_altitudes

log = logging.getLogger(__name__)

#: The rungs a daily restart climbs (module doc).
STEPS = ("restart", "home")
#: Alpaca ``ShutterStatus`` closed.
SHUTTER_CLOSED = 1
#: PWI's clock further than this from this host's (s) counts as wrong.
CLOCK_TOLERANCE = 5.0
#: How long (s, polled each second) a park may take to complete.
PARK_POLLS = 300


class Refused(Exception):
    """A guard refused: nothing was done."""


def restartable(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The telescopes of an enclosure config whose telescope ladder has a
    ``restart`` hook -> their config entry."""
    out = {}
    for name, t in (config.get("telescopes") or {}).items():
        pol = ((t or {}).get("recovery") or {}).get("telescope") or {}
        if pol.get("restart"):
            out[name] = t
    return out


def daily_policy(entry: dict[str, Any]) -> DevicePolicy:
    """The telescope's own ladder policy with only :data:`STEPS`."""
    pol = {k: v for k, v in entry["recovery"]["telescope"].items() if not k.startswith("_")}
    pol["steps"] = list(STEPS)
    pol.pop("escalate", None)
    return DevicePolicy.from_dict(pol)


def _address(spec: Any) -> tuple[str, int]:
    """``host:port/N`` (or ``{"address": ...}``) -> (host:port, N)."""
    if isinstance(spec, dict):
        spec = spec["address"]
    addr, _, num = str(spec).partition("/")
    return addr, int(num or 0)


async def sun_and_shutter(
    config: dict[str, Any], min_sun_alt: float, now: datetime, dome: Any | None
) -> None:
    """Refuse unless the Sun is up and the shutter closed."""
    alt = float(sun_altitudes(site_from_config(config), [now])[0])
    if alt <= min_sun_alt:
        raise Refused(f"the Sun is at {alt:.1f} deg, not above {min_sun_alt:g}")
    if dome is not None:
        status = int(await dome.get("ShutterStatus", timeout=10.0))
        if status != SHUTTER_CLOSED:
            raise Refused(f"the shutter is not closed (ShutterStatus {status})")


async def restart_one(
    name: str,
    entry: dict[str, Any],
    *,
    event: Callable[..., None],
    sleep: Callable[[float], Any] = asyncio.sleep,
    check_only: bool = False,
) -> dict[str, Any]:
    """Restart one telescope's PWI (module doc). Returns its report;
    raises :class:`Refused` if it is not parked."""
    addr, num = _address(entry["telescope"])
    owner = DeviceOwner(
        f"{name}.telescope",
        lambda: AlpacaDevice(addr, "telescope", num),
        Timeline(),
        default_timeout=30.0,
    )
    grant = owner.grant("pwi-daily")
    try:
        if await grant.get("AtPark") is not True:
            # A PWI server restarted by day (a deploy) reads park_state
            # "unknown" for a mount still standing at its park position.
            rep = json.loads(await grant.call("Action", "Status", ""))
            if not (rep.get("park_state") == "unknown" and rep.get("at_park_position") is True):
                raise Refused(f"{name} is not parked")
            event("pwi_daily_at_park_position", telescope=name)
        if check_only:
            return {"telescope": name, "checked": True}
        ladder = RecoveryLadder(
            name,
            {"telescope": daily_policy(entry)},
            event=lambda what, **kw: event(what, telescope=name, **kw),
            alarm=lambda text: log.warning("%s", text),
            sleep=sleep,
        )
        res = await ladder.recover(
            "telescope",
            reconnect=lambda: owner.reconnect("pwi-daily"),
            probe=lambda m: grant.get(m),
            call=lambda m, *a: grant.call(m, *a),
        )
        report: dict[str, Any] = {
            "telescope": name,
            "recovered": res.recovered,
            "tried": [f"{r}: {o}" for r, o in res.tried],
        }
        if not res.recovered:
            return report
        if await grant.get("AtPark") is not True:
            event("pwi_daily_park", telescope=name)
            await grant.call("Park", timeout=300.0)
            for _ in range(PARK_POLLS):
                if await grant.get("AtPark") is True:
                    break
                await sleep(1.0)
        report["parked"] = await grant.get("AtPark") is True
        status = json.loads(await grant.call("Action", "Status", ""))
        off = status.get("clock_offset_s")
        report["clock_offset_s"] = off
        report["homed"] = status.get("homed")
        report["ok"] = bool(
            report["parked"] and off is not None and abs(float(off)) <= CLOCK_TOLERANCE
        )
        return report
    finally:
        owner.close()


async def run(
    config: dict[str, Any],
    *,
    telescopes: list[str] | None = None,
    min_sun_alt: float = 0.0,
    now: datetime | None = None,
    event: Callable[..., None] = lambda what, **kw: None,
    sleep: Callable[[float], Any] = asyncio.sleep,
    check_only: bool = False,
) -> tuple[int, list[dict[str, Any]]]:
    """The daily restart of one enclosure (module doc): (exit status,
    one report per telescope)."""
    todo = restartable(config)
    if telescopes:
        unknown = set(telescopes) - set(todo)
        if unknown:
            raise ValueError(f"no restart hook for {sorted(unknown)}")
        todo = {k: v for k, v in todo.items() if k in telescopes}
    if not todo:
        return 0, []
    dome_spec = (config.get("devices") or {}).get("dome")
    dome_owner = None
    if dome_spec:
        addr, num = _address(dome_spec)
        # Connecting the dome (an owner connects before its first read)
        # only reads the enclosure's status.
        dome_owner = DeviceOwner(
            "dome",
            lambda: AlpacaDevice(addr, "dome", num),
            Timeline(),
            default_timeout=10.0,
        )
    try:
        dome = dome_owner.grant("pwi-daily") if dome_owner is not None else None
        await sun_and_shutter(config, min_sun_alt, now or datetime.now(UTC), dome)
    except Refused as exc:
        event("pwi_daily_refused", why=str(exc))
        return 2, [{"refused": str(exc)}]
    finally:
        if dome_owner is not None:
            dome_owner.close()
    reports, status = [], 0
    for name, entry in todo.items():
        try:
            r = await restart_one(name, entry, event=event, sleep=sleep, check_only=check_only)
        except Refused as exc:
            event("pwi_daily_refused", telescope=name, why=str(exc))
            reports.append({"telescope": name, "refused": str(exc)})
            status = max(status, 2)
            continue
        except Exception as exc:  # one telescope's failure must not stop the next
            log.exception("%s: daily PWI restart", name)
            r = {"telescope": name, "error": f"{type(exc).__name__}: {exc}"}
        event("pwi_daily_done", **r)
        reports.append(r)
        if not check_only and not r.get("ok"):
            status = 1
    return status, reports


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", required=True, help="the enclosure's sequencer config")
    ap.add_argument("--telescope", action="append", help="only this telescope (repeatable)")
    ap.add_argument("--min-sun-alt", type=float, default=0.0, help="refuse unless the Sun is above")
    ap.add_argument("--check", action="store_true", help="run the guards only")
    ap.add_argument("--log", help="append JSON events here")
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    sink = Path(args.log) if args.log else None

    def event(what: str, **kw: Any) -> None:
        rec = {"time": datetime.now(UTC).isoformat(timespec="seconds"), "event": what, **kw}
        log.info("%s", json.dumps(rec, default=str))
        if sink is not None:
            with sink.open("a") as f:
                f.write(json.dumps(rec, default=str) + "\n")

    try:
        config = load_config(args.config)
        status, reports = asyncio.run(
            run(
                config,
                telescopes=args.telescope,
                min_sun_alt=args.min_sun_alt,
                event=event,
                check_only=args.check,
            )
        )
    except (OSError, ValueError) as exc:
        ap.error(str(exc))
    print(json.dumps(reports, indent=1, default=str))
    sys.exit(status)


if __name__ == "__main__":
    main()
