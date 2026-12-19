"""The spectrograph's session board: one spectrum, fed by every enclosure.

All spectroscopic telescopes observe the same star in the same exposure
(docs/kiwispec.md, "Shared sessions"). The leading sequencer (MINERVA:
Aqawan 1's) *opens* a session for the spectrum it is about to take; the
other sequencers see it (``view()``), point their telescopes at the same
star and *feed* it: ``announced`` (slewing/acquiring), ``ready`` (on target
and guiding), ``dropped`` (gave up) or ``left``. The leader's ``/expose``
then takes the session's fresh ``ready`` feeders with it
(:meth:`SpectrumSessions.for_expose`), and the leader *ends* the session.

Pure bookkeeping: no I/O, a clock passed in (tests use a fake one). The
KiwiSpec service is a single asyncio thread, but every method takes a lock
anyway, so the class is safe from threads too. Every view is plain JSON.

A feeder is *stale* when it has not posted for ``feeder_stale`` s (a joiner
re-posts its state every ~10 s). A session whose owner has neither
heartbeated nor touched it (open, an own feed, for_expose, end) for
``heartbeat_stale`` s is ended with outcome ``owner_lost``.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

FEED_STATES = ("announced", "ready", "dropped", "left")
#: Ended sessions kept, so a late feed or end gets "closed", not "unknown".
KEEP_ENDED = 20


class SessionBusy(Exception):
    """Another client's session is live (forming or exposing)."""

    def __init__(self, message: str, session: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.session = session


class SessionClosed(Exception):
    """The session no longer takes this (it is exposing or has ended)."""


class SpectrumSessions:
    def __init__(
        self,
        clock: Callable[[], float] = time.time,
        feeder_stale: float = 30.0,
        heartbeat_stale: float = 120.0,
    ) -> None:
        self.clock = clock
        self.feeder_stale = feeder_stale
        self.heartbeat_stale = heartbeat_stale
        self._lock = threading.RLock()
        self._sessions: OrderedDict[str, dict[str, Any]] = OrderedDict()
        #: The live session's id (forming or exposing), else None.
        self._live: str | None = None
        #: The last session that ended (view() shows it when none is live).
        self._last: str | None = None
        #: client -> {"role", "working", "t"}.
        self._heartbeats: dict[str, dict[str, Any]] = {}

    # -- internals ------------------------------------------------------------------

    def _get(self, session_id: str) -> dict[str, Any]:
        s = self._sessions.get(session_id)
        if s is None:
            raise KeyError(f"no session {session_id!r}")
        return s

    def _end(self, s: dict[str, Any], outcome: str) -> None:
        if s["state"] == "ended":
            return
        s["state"], s["outcome"], s["ended_at"] = "ended", str(outcome), self.clock()
        if self._live == s["id"]:
            self._live = None
        self._last = s["id"]

    def _reap(self) -> None:
        """End the live session if its owner has gone quiet."""
        if self._live is None:
            return
        s = self._sessions[self._live]
        hb = self._heartbeats.get(s["client"], {}).get("t", float("-inf"))
        if self.clock() - max(hb, s["touched"]) > self.heartbeat_stale:
            self._end(s, "owner_lost")

    def _fresh(self, s: dict[str, Any], state: str) -> list[str]:
        now = self.clock()
        return [
            tel
            for tel, f in s["feeders"].items()
            if f["state"] == state and now - f["t"] <= self.feeder_stale
        ]

    def _session_view(self, s: dict[str, Any]) -> dict[str, Any]:
        now = self.clock()
        return {
            **s["info"],
            "id": s["id"],
            "client": s["client"],
            "join_until": s["join_until"],
            "opened": s["opened"],
            "state": s["state"],
            "outcome": s["outcome"],
            "ended_at": s["ended_at"],
            "feeders": {
                tel: {
                    "client": f["client"],
                    "state": f["state"],
                    "age": round(now - f["t"], 1),
                    "why": f["why"],
                }
                for tel, f in s["feeders"].items()
            },
            "fresh_ready": self._fresh(s, "ready"),
            "fresh_announced": self._fresh(s, "announced"),
        }

    # -- the API --------------------------------------------------------------------

    def heartbeat(self, client: str, role: str, working: list[str]) -> None:
        with self._lock:
            self._heartbeats[str(client)] = {
                "role": str(role),
                "working": [str(t) for t in working],
                "t": self.clock(),
            }

    def open(self, client: str, info: dict[str, Any], join_until: float) -> dict[str, Any]:
        """Open a session (state ``forming``) and return its view."""
        with self._lock:
            self._reap()
            if self._live is not None:
                live = self._sessions[self._live]
                if live["client"] != client:
                    raise SessionBusy(
                        f"session {live['id']} of {live['client']} is {live['state']}",
                        self._session_view(live),
                    )
                self._end(live, "replaced")
            now = self.clock()
            sid = uuid.uuid4().hex[:12]
            self._sessions[sid] = {
                "id": sid,
                "client": str(client),
                "info": dict(info),
                "join_until": float(join_until),
                "opened": now,
                "touched": now,
                "state": "forming",
                "outcome": None,
                "ended_at": None,
                "feeders": {},
            }
            self._live = sid
            ended = [
                k for k, v in self._sessions.items() if v["state"] == "ended" and k != self._last
            ]
            for k in ended[: max(0, len(ended) - KEEP_ENDED)]:
                del self._sessions[k]
            return self._session_view(self._sessions[sid])

    def feed(
        self,
        session_id: str,
        telescope: str,
        client: str,
        state: str,
        header: dict[str, Any] | None = None,
        targets: dict[str, Any] | None = None,
        why: str | None = None,
    ) -> dict[str, Any]:
        """Record a telescope's state in a session; return the session's view."""
        if state not in FEED_STATES:
            raise ValueError(f"state must be one of {FEED_STATES}, not {state!r}")
        with self._lock:
            self._reap()
            s = self._get(session_id)
            if state in ("announced", "ready") and s["state"] != "forming":
                raise SessionClosed(f"session {session_id} is {s['state']}")
            now = self.clock()
            s["feeders"][str(telescope)] = {
                "client": str(client),
                "state": state,
                "t": now,
                "why": why,
                "header": header,
                "targets": targets,
            }
            if client == s["client"]:
                s["touched"] = now
            return self._session_view(s)

    def end(self, session_id: str, outcome: str) -> None:
        with self._lock:
            self._end(self._get(session_id), outcome)

    def for_expose(self, session_id: str) -> list[dict[str, Any]]:
        """Mark the session exposing; return its fresh ready feeders
        (``[{telescope, client, header, targets}]``)."""
        with self._lock:
            self._reap()
            s = self._get(session_id)
            if s["state"] == "ended":
                raise SessionClosed(f"session {session_id} ended ({s['outcome']})")
            s["state"], s["touched"] = "exposing", self.clock()
            return [
                {
                    "telescope": tel,
                    "client": s["feeders"][tel]["client"],
                    "header": s["feeders"][tel]["header"],
                    "targets": s["feeders"][tel]["targets"],
                }
                for tel in self._fresh(s, "ready")
            ]

    def view(self) -> dict[str, Any]:
        with self._lock:
            self._reap()
            sid = self._live or self._last
            s = None if sid is None else self._sessions.get(sid)
            now = self.clock()
            return {
                "session": None if s is None else self._session_view(s),
                "heartbeats": {
                    c: {"role": h["role"], "working": h["working"], "age": round(now - h["t"], 1)}
                    for c, h in self._heartbeats.items()
                },
            }
