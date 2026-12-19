"""The decisions a night keeps: one state file shared by its sequencer runs.

An observing night is several sequencer processes
(``deploy/robofast-sequencer@.service``): the evening calibrations, the
night (restarted after a crash), the morning calibrations. Each is a new
:class:`~robofast.sequencer.Sequencer`. What one of them decided *for the
night* must hold in the others, or the next run undoes it (MINERVA dry run
2026-11-29: T2's camera, disabled for the night in the evening calibrations
after its one allowed power cycle, was tried again in the morning
calibrations, and its outlet power-cycled a second time):

* a telescope that **gave up** for the night stays given up;
* a camera **disabled** for the night stays disabled (the plan is told);
* the recovery ladder's **power cycles** (robofast/recovery.py:
  ``max_powercycles`` a night, ``min_interval`` between them) count across
  the runs, and so do the power cycles in a row that did not bring a device
  back (``max_failed_powercycles``);
* the **incidents** go on numbering (``t2-camera-2``, not ``-1`` again),
  and the escalation agent's runs per device (``max_per_night``) and the
  faults it has been given count across the runs;
* a **rotator home** (at most one a night per telescope, robofast's only
  on evidence that the rotator lost its position) is not run again;
* the **spectrograph restarts** (the sequencer's restart rung for the
  spectrograph PC's server: ``max_restarts`` a night, ``min_interval``
  between them) count across the runs.

The sequencer writes them to its night state file (the enclosure config's
``night_state``; by default ``<sequencer name>-night-state.json`` next to
its ``status_file``; robofast/sequencer_service.py) whenever one changes
(atomically: a temporary file, then a rename), and every run reads it at its
start. The file names its night (:class:`~robofast.clock.NightRule`, the
same night name as the frames): a file from another night is ignored, so
everything resets at the next night. An unreadable file is moved aside
(``.corrupt-<time>``) and the run starts the night afresh, with an alarm.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

__all__ = ["NightState", "TelescopeNight"]

#: The file format's version.
VERSION = 1


class TelescopeNight:
    """One telescope's night so far (the file's ``telescopes`` entry)."""

    def __init__(self, d: dict[str, Any] | None = None) -> None:
        d = d or {}
        #: Why it is out for the rest of the night (None: it is not): only
        #: what no check can clear (robofast/sequencer.py, "Sitting out").
        self.gave_up: str | None = _str_or_none(d.get("gave_up"))
        #: Why it is sitting out now (None: it is not), the device whose
        #: check lets it back, and whether only an agent's retry or an
        #: operator's readmit may (robofast/sequencer.py, "Sitting out").
        self.sitting_out: str | None = _str_or_none(d.get("sitting_out"))
        self.sit_out_device: str | None = _str_or_none(d.get("sit_out_device"))
        self.readmit_required = bool(d.get("readmit_required", False))
        #: Why its camera is disabled for the night (None: it is not).
        self.camera_disabled: str | None = _str_or_none(d.get("camera_disabled"))
        #: Power cycles by device kind: when (the sequencer's clock, UTC).
        self.powercycles: dict[str, list[datetime]] = {
            str(k): [datetime.fromisoformat(t) for t in v]
            for k, v in (d.get("powercycles") or {}).items()
        }
        #: Power cycles in a row that did not bring the device back, by
        #: device kind (``max_failed_powercycles``).
        self.failed_powercycles: dict[str, int] = {
            str(k): int(v) for k, v in (d.get("failed_powercycles") or {}).items()
        }
        #: Incidents opened tonight.
        self.incidents = int(d.get("incidents", 0))
        #: Escalation agent runs by device kind tonight.
        self.agent_runs: dict[str, int] = {
            str(k): int(v) for k, v in (d.get("agent_runs") or {}).items()
        }
        #: Faults given to an agent tonight: signature -> when.
        self.faults_escalated: dict[str, str] = {
            str(k): str(v) for k, v in (d.get("faults_escalated") or {}).items()
        }
        #: The rotator home robofast ran tonight (at most one: its outcome
        #: and when; None: none). docs/guider.md, "Rotation".
        self.rotator_home: str | None = _str_or_none(d.get("rotator_home"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "gave_up": self.gave_up,
            "sitting_out": self.sitting_out,
            "sit_out_device": self.sit_out_device,
            "readmit_required": self.readmit_required,
            "camera_disabled": self.camera_disabled,
            "powercycles": {k: [t.isoformat() for t in v] for k, v in self.powercycles.items()},
            "failed_powercycles": dict(self.failed_powercycles),
            "incidents": self.incidents,
            "agent_runs": dict(self.agent_runs),
            "faults_escalated": dict(self.faults_escalated),
            "rotator_home": self.rotator_home,
        }

    def empty(self) -> bool:
        return self.to_dict() == TelescopeNight().to_dict()


def _str_or_none(v: Any) -> str | None:
    return None if v is None else str(v)


class NightState:
    """The night state file (module doc). ``night(when)`` names the night
    ``when`` belongs to (:meth:`robofast.clock.NightRule.name`); ``clock``
    is the sequencer's."""

    def __init__(
        self, path: str | Path, night: Callable[[datetime], str], clock: Callable[[], datetime]
    ) -> None:
        self.path = Path(path)
        self.night_of = night
        self.clock = clock
        #: The night the state is for (set by :meth:`load`).
        self.night: str | None = None
        self.telescopes: dict[str, TelescopeNight] = {}
        #: Tonight's restarts of the spectrograph PC's server (the
        #: sequencer's clock, UTC).
        self.spectrograph_restarts: list[datetime] = []
        #: What :meth:`load` found: "restored", "new night" (none, or another
        #: night's), or "unreadable: ..." (moved aside).
        self.loaded = ""

    def load(self) -> NightState:
        """Read the file for tonight (module doc); returns self."""
        self.night = self.night_of(self.clock())
        self.telescopes = {}
        self.spectrograph_restarts = []
        if not self.path.exists():
            self.loaded = "new night"
            return self
        try:
            d = json.loads(self.path.read_text())
            if not isinstance(d, dict):
                raise ValueError("not a JSON object")
            if d.get("night") != self.night:
                self.loaded = f"new night (the file is {d.get('night')}'s)"
                return self
            tels = {str(k): TelescopeNight(v) for k, v in (d.get("telescopes") or {}).items()}
            spec = d.get("spectrograph") or {}
            restarts = [datetime.fromisoformat(t) for t in spec.get("restarts") or []]
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            aside = self.path.with_name(
                f"{self.path.name}.corrupt-{self.clock().strftime('%Y%m%dT%H%M%S')}"
            )
            try:
                os.replace(self.path, aside)
            except OSError:
                log.exception("could not move %s aside", self.path)
            self.loaded = f"unreadable ({exc!r}); moved to {aside.name}"
            log.error("night state %s unreadable (%r); moved to %s", self.path, exc, aside)
            return self
        self.telescopes = tels
        self.spectrograph_restarts = restarts
        self.loaded = "restored"
        return self

    def telescope(self, name: str) -> TelescopeNight:
        return self.telescopes.setdefault(name, TelescopeNight())

    def save(self) -> None:
        """Write the file (atomically). Never raises: a night that cannot
        keep its state goes on, logged."""
        if self.night is None:
            self.night = self.night_of(self.clock())
        data = {
            "version": VERSION,
            "night": self.night,
            "saved": self.clock().isoformat(),
            "telescopes": {k: v.to_dict() for k, v in sorted(self.telescopes.items())},
            "spectrograph": {"restarts": [t.isoformat() for t in self.spectrograph_restarts]},
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, indent=1))
            os.replace(tmp, self.path)
        except OSError:
            log.exception("could not save the night state to %s", self.path)
