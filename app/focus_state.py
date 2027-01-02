"""Focus status file: what TeaMode is doing right now, for other programs.

A separate program (focustimer-sync) reads this file to know when a
TeaMode session or break is running. The bot only writes it; it never
runs anything on the reader's behalf. Enabled by ``TEAMODE_FOCUS_STATE_PATH``
(unset or empty: no file writes at all).

File shape (version 1), rewritten whole and atomically (a temp file in
the same directory, then ``os.replace``) after every change::

    {"version": 1,
     "updated_at": "<ISO-8601 UTC>",
     "sessions": [{"id", "mode", "state", "guild_id", "text_channel_id",
                   "facilitator", "participants", "intention",
                   "started_at", "ends_at", "ended_at", "status"}],
     "break": null | {"started_at", "ends_at", "long"}}

Ids are strings; timestamps are ISO-8601 UTC with an offset. ``state`` is
``active`` (timer running), ``followup`` (Reflect / chain prompt) or
``ended``. Ended sessions stay for ``FOCUS_STATE_ENDED_RETENTION_HOURS``
and are pruned on the next write after that. Only sessions that reached
ACTIVE appear; one cancelled before its timer started never does.

Breaks are tracked per text channel; the file has a single ``break``
slot, so when more than one channel is on a break it shows the one
ending last.

Discord-free, with an injectable clock. A failed write is logged at
WARNING and never raised, so it cannot break the session flow.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from app.constants import FOCUS_STATE_ENDED_RETENTION_HOURS

logger = logging.getLogger(__name__)

FOCUS_STATE_VERSION = 1

FocusSessionState = Literal["active", "followup", "ended"]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    """Return *value* as ISO-8601 UTC with an offset, or ``None``."""
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def _parse_iso(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp read back from the file (``None`` stays
    ``None``). Raises ``ValueError`` / ``TypeError`` on anything else."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"expected an ISO-8601 string, got {value!r}")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp {value!r} has no UTC offset")
    return parsed


def _optional_str(value: object) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise TypeError(f"expected a string or null, got {value!r}")


@dataclass
class FocusSession:
    """One session as the focus status file shows it."""

    session_id: int
    mode: str
    state: FocusSessionState
    guild_id: str
    text_channel_id: str
    facilitator: str | None
    intention: str | None
    started_at: datetime | None
    ends_at: datetime | None
    participant_ids: set[str] = field(default_factory=set[str])
    # Only for sessions read back from an earlier file at startup, whose
    # participant ids were not kept (the file stores only the count).
    participant_count: int | None = None
    ended_at: datetime | None = None
    status: str | None = None

    def to_json(self) -> dict[str, Any]:
        """Return the session's entry in the file's ``sessions`` list."""
        participants = (
            self.participant_count
            if self.participant_count is not None
            else len(self.participant_ids)
        )
        return {
            "id": str(self.session_id),
            "mode": self.mode,
            "state": self.state,
            "guild_id": self.guild_id,
            "text_channel_id": self.text_channel_id,
            "facilitator": self.facilitator,
            "participants": participants,
            "intention": self.intention,
            "started_at": _iso(self.started_at),
            "ends_at": _iso(self.ends_at),
            "ended_at": _iso(self.ended_at),
            "status": self.status,
        }

    @classmethod
    def from_ended_json(cls, raw: object) -> FocusSession | None:
        """Rebuild an ``ended`` entry read from an earlier file.

        Returns ``None`` for an entry that is not ended (a session the last
        process left active or in follow-up). Raises ``KeyError`` /
        ``TypeError`` / ``ValueError`` for a malformed entry.
        """
        if not isinstance(raw, dict):
            raise TypeError(f"session entry is not an object: {raw!r}")
        if raw["state"] != "ended":
            return None
        participants = raw["participants"]
        if not isinstance(participants, int):
            raise TypeError(f"participants is not an int: {participants!r}")
        return cls(
            session_id=int(raw["id"]),
            mode=str(raw["mode"]),
            state="ended",
            guild_id=str(raw["guild_id"]),
            text_channel_id=str(raw["text_channel_id"]),
            facilitator=_optional_str(raw["facilitator"]),
            intention=_optional_str(raw["intention"]),
            started_at=_parse_iso(raw["started_at"]),
            ends_at=_parse_iso(raw["ends_at"]),
            participant_count=participants,
            ended_at=_parse_iso(raw["ended_at"]),
            status=_optional_str(raw["status"]),
        )


@dataclass
class FocusBreak:
    """A break in progress in one text channel."""

    started_at: datetime
    ends_at: datetime
    long: bool

    def to_json(self) -> dict[str, Any]:
        return {
            "started_at": _iso(self.started_at),
            "ends_at": _iso(self.ends_at),
            "long": self.long,
        }


def write_atomically(path: Path, text: str) -> None:
    """Replace *path* with *text* in one step (creating parent directories).

    Written to a temp file in the same directory, then ``os.replace``d over
    *path*, so a reader never sees a half-written file. Raises ``OSError``
    on failure (the temp file is removed first).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            tmp.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


class FocusState:
    """In-memory model of the focus status file, rewritten on every change.

    Constructed with ``path=None`` (or an empty string) the feature is off:
    every method is a no-op and nothing is ever written.
    """

    def __init__(
        self,
        path: str | Path | None,
        *,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._path = Path(path) if path else None
        self._now = now
        self._sessions: dict[int, FocusSession] = {}
        self._breaks: dict[int, FocusBreak] = {}

    @property
    def enabled(self) -> bool:
        return self._path is not None

    # ------------------------------------------------------------------
    # Startup
    # ------------------------------------------------------------------

    def reset_at_startup(self) -> None:
        """Rewrite the file with no active or follow-up sessions.

        Called once at startup, after crash reconcile: nothing from the last
        process is still running. Recent ended sessions are kept if the file
        can be read; an unreadable or malformed file is logged at WARNING and
        replaced with a fresh one.
        """
        if self._path is None:
            return
        self._sessions = {}
        self._breaks = {}
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = None
        except OSError as exc:
            logger.warning(
                "Cannot read focus status file %s (%s) — starting fresh",
                self._path,
                exc,
            )
            text = None
        if text is not None:
            try:
                self._sessions = self._load_ended(text)
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                logger.warning(
                    "Focus status file %s is corrupt (%s) — starting fresh",
                    self._path,
                    exc,
                )
                self._sessions = {}
        self._write()

    @staticmethod
    def _load_ended(text: str) -> dict[int, FocusSession]:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise TypeError("top level is not an object")
        raw_sessions = data["sessions"]
        if not isinstance(raw_sessions, list):
            raise TypeError("sessions is not a list")
        kept: dict[int, FocusSession] = {}
        for raw in raw_sessions:
            ended = FocusSession.from_ended_json(raw)
            if ended is not None:
                kept[ended.session_id] = ended
        return kept

    # ------------------------------------------------------------------
    # Session and break events
    # ------------------------------------------------------------------

    def session_active(
        self,
        *,
        session_id: int,
        mode: str,
        guild_id: str,
        text_channel_id: str,
        facilitator: str | None,
        participant_ids: list[str],
        intention: str | None,
        started_at: datetime,
        ends_at: datetime | None,
    ) -> None:
        """Record that *session_id*'s timer started."""
        if self._path is None:
            return
        self._sessions[session_id] = FocusSession(
            session_id=session_id,
            mode=mode,
            state="active",
            guild_id=guild_id,
            text_channel_id=text_channel_id,
            facilitator=facilitator,
            intention=intention,
            started_at=started_at,
            ends_at=ends_at,
            participant_ids=set(participant_ids),
        )
        self._write()

    def participant_joined(self, session_id: int, user_id: str) -> None:
        """Count a late joiner (a user already counted is not counted twice)."""
        entry = self._live(session_id)
        if entry is None or user_id in entry.participant_ids:
            return
        entry.participant_ids.add(user_id)
        self._write()

    def facilitator_changed(self, session_id: int, facilitator: str | None) -> None:
        """Show *facilitator* after a handoff."""
        entry = self._live(session_id)
        if entry is None or entry.facilitator == facilitator:
            return
        entry.facilitator = facilitator
        self._write()

    def session_followup(self, session_id: int) -> None:
        """Record that *session_id*'s timer finished (follow-up begins)."""
        entry = self._live(session_id)
        if entry is None:
            return
        entry.state = "followup"
        self._write()

    def session_ended(self, session_id: int, status: str) -> None:
        """Record that *session_id* reached the terminal *status*.

        A session the file never showed (it ended before its timer started)
        is ignored.
        """
        entry = self._live(session_id)
        if entry is None:
            return
        entry.state = "ended"
        entry.ended_at = self._now()
        entry.status = status
        self._write()

    def break_started(
        self,
        channel_id: int,
        *,
        started_at: datetime,
        ends_at: datetime,
        long: bool,
    ) -> None:
        """Record a break starting in *channel_id*."""
        if self._path is None:
            return
        self._breaks[channel_id] = FocusBreak(
            started_at=started_at, ends_at=ends_at, long=long
        )
        self._write()

    def break_ended(self, channel_id: int) -> None:
        """Record *channel_id*'s break ending or being cancelled."""
        if self._path is None or self._breaks.pop(channel_id, None) is None:
            return
        self._write()

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------

    def _live(self, session_id: int) -> FocusSession | None:
        """Return *session_id*'s entry if it is active or in follow-up."""
        if self._path is None:
            return None
        entry = self._sessions.get(session_id)
        if entry is None or entry.state == "ended":
            return None
        return entry

    def _prune(self, now: datetime) -> None:
        cutoff = now - timedelta(hours=FOCUS_STATE_ENDED_RETENTION_HOURS)
        self._sessions = {
            sid: entry
            for sid, entry in self._sessions.items()
            if entry.state != "ended"
            or entry.ended_at is None
            or entry.ended_at >= cutoff
        }

    def to_json(self) -> dict[str, Any]:
        """Return the whole file's content as a JSON-ready dict."""
        current_break = max(
            self._breaks.values(), key=lambda b: b.ends_at, default=None
        )
        return {
            "version": FOCUS_STATE_VERSION,
            "updated_at": _iso(self._now()),
            "sessions": [
                entry.to_json()
                for entry in sorted(self._sessions.values(), key=lambda e: e.session_id)
            ],
            "break": current_break.to_json() if current_break is not None else None,
        }

    def _write(self) -> None:
        """Prune, then rewrite the file. Never raises."""
        if self._path is None:
            return
        self._prune(self._now())
        try:
            text = json.dumps(self.to_json(), ensure_ascii=False, indent=2) + "\n"
            write_atomically(self._path, text)
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("Failed to write focus status file %s: %s", self._path, exc)
