"""The rotator home's persistent guard: no homing loops, ever (JDE 2026-12-11).

The rotator home search is fragile, so the sequencer homes a rotator only
on evidence (docs/guider.md, "Evidence and rotator home") and this file
makes sure it never does so twice for the same problem. Per telescope it
keeps, in one JSON file that outlives runs and nights (it is not the night
state, which starts afresh each night):

* ``disabled``: automatic homing is off until a person re-enables it, with
  the reason, the alarm (``rotator_home_failed``, ``skypa_offset_changed``,
  ``rotator_home_interrupted``, ``rotator_home_unverified``) and the time.
  Set when a home fails, when the first acquisition after a home still
  disagrees with the configured sky PA, when a home was started and never
  finished (the process died during it), or when the evidence comes back
  before a home was verified.
* ``in_progress``: a home started and not yet finished.
* ``pending_verify``: a home finished; the next acquisition decides
  whether it fixed the sky PA. No home while one is pending.

While disabled the guider still measures every acquisition, raises
``skypa_mismatch`` and rescues a failing acquisition; only the home is off.

Re-enabling is an operator's act, logged here (``log``, the last 200) and
by the caller: the observer console's ``enable_rotator_home`` action, or
from a shell::

    python -m robofast.rotator_home_guard FILE status
    python -m robofast.rotator_home_guard FILE enable t4 --operator NAME --reason TEXT

The file is read afresh on every question and written atomically, so a
shell's re-enable is seen by a running sequencer at once. A file that
cannot be read answers "not allowed" (and is not overwritten).
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LOG_KEEP = 200


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class GuardUnreadable(RuntimeError):
    """The guard file exists but cannot be read: homing is refused."""


class RotatorHomeGuard:
    def __init__(self, path: str | Path, now=_now) -> None:
        self.path = Path(path)
        self.now = now

    # -- file ---------------------------------------------------------------

    def read(self) -> dict[str, Any]:
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return {"telescopes": {}, "log": []}
        except OSError as exc:
            raise GuardUnreadable(f"{self.path}: {exc}") from exc
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise GuardUnreadable(f"{self.path}: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("telescopes", {}), dict):
            raise GuardUnreadable(f"{self.path}: not a guard file")
        data.setdefault("telescopes", {})
        data.setdefault("log", [])
        return data

    def _write(self, data: dict[str, Any]) -> None:
        data["log"] = data.get("log", [])[-LOG_KEEP:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{secrets.token_hex(4)}.tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, self.path)

    def _update(self, telescope: str, action: str, **fields: Any) -> dict[str, Any]:
        data = self.read()
        entry = data["telescopes"].setdefault(telescope, {})
        entry.update(fields)
        data["log"].append({"time": self.now(), "telescope": telescope, "action": action})
        self._write(data)
        return entry

    # -- questions ----------------------------------------------------------

    def state(self, telescope: str) -> dict[str, Any]:
        """``disabled``, ``in_progress``, ``pending_verify`` (each None or a
        dict with its time); ``{"unreadable": why}`` for a bad file."""
        try:
            entry = self.read()["telescopes"].get(telescope) or {}
        except GuardUnreadable as exc:
            return {"unreadable": str(exc)}
        return {k: entry.get(k) for k in ("disabled", "in_progress", "pending_verify")}

    def blocked(self, telescope: str) -> str | None:
        """Why ``telescope``'s rotator must not be homed now (None: it may).
        A home left ``in_progress`` (the process died during it) disables
        homing here."""
        st = self.state(telescope)
        if "unreadable" in st:
            return f"guard file unreadable ({st['unreadable']})"
        if st["in_progress"]:
            since = st["in_progress"].get("since")
            self.disable(
                telescope,
                f"a home started at {since} never finished",
                "rotator_home_interrupted",
            )
            return self.state(telescope)["disabled"]["reason"]
        if st["disabled"]:
            return f"disabled: {st['disabled'].get('reason')}"
        if st["pending_verify"]:
            return "the last home is not verified yet"
        return None

    # -- the sequencer's records ---------------------------------------------

    def started(self, telescope: str) -> None:
        self._update(telescope, "started", in_progress={"since": self.now()})

    def done(self, telescope: str) -> None:
        self._update(telescope, "done", in_progress=None, pending_verify={"since": self.now()})

    def verified(self, telescope: str) -> None:
        self._update(telescope, "verified", pending_verify=None)

    def disable(self, telescope: str, reason: str, alarm: str) -> None:
        self._update(
            telescope,
            f"disabled ({alarm})",
            in_progress=None,
            pending_verify=None,
            disabled={"reason": reason, "alarm": alarm, "since": self.now()},
        )

    def enable(self, telescope: str, operator: str, reason: str) -> bool:
        """An operator's re-enable (logged with who and why). Returns
        whether homing had been disabled."""
        if not operator or not reason:
            raise ValueError("re-enabling rotator homing needs an operator and a reason")
        data = self.read()
        entry = data["telescopes"].setdefault(telescope, {})
        was = entry.get("disabled")
        entry.update(disabled=None, in_progress=None, pending_verify=None)
        data["log"].append(
            {
                "time": self.now(),
                "telescope": telescope,
                "action": "enabled",
                "operator": operator,
                "reason": reason,
                "was": was,
            }
        )
        self._write(data)
        return was is not None


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m robofast.rotator_home_guard", description=__doc__)
    p.add_argument("file")
    p.add_argument("action", choices=("status", "enable"))
    p.add_argument("telescope", nargs="?")
    p.add_argument("--operator", default="")
    p.add_argument("--reason", default="")
    a = p.parse_args(argv)
    guard = RotatorHomeGuard(a.file)
    if a.action == "status":
        print(json.dumps(guard.read(), indent=1))
        return 0
    if not a.telescope:
        p.error("enable needs a telescope")
    try:
        was = guard.enable(a.telescope, a.operator, a.reason)
    except ValueError as exc:
        p.error(str(exc))
    print(f"{a.telescope}: rotator homing enabled (was {'disabled' if was else 'not disabled'})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
