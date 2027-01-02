"""Tests for app.focus_state — the focus status file focustimer-sync reads."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from app import focus_state
from app.constants import FOCUS_STATE_ENDED_RETENTION_HOURS
from app.focus_state import FocusState

T0 = datetime(2027, 1, 2, 17, 10, tzinfo=timezone.utc)


class FakeClock:
    """A settable UTC clock."""

    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _start(state: FocusState, session_id: int = 412, **overrides: Any) -> None:
    kwargs: dict[str, Any] = {
        "session_id": session_id,
        "mode": "voice",
        "guild_id": "222",
        "text_channel_id": "333",
        "facilitator": "Alice",
        "participant_ids": ["111", "112", "113"],
        "intention": "finish the changelog",
        "started_at": T0,
        "ends_at": T0 + timedelta(minutes=50),
    }
    kwargs.update(overrides)
    state.session_active(**kwargs)


# ---------------------------------------------------------------------------
# Shape
# ---------------------------------------------------------------------------


def test_active_session_serialises_to_version_1_shape(tmp_path: Path) -> None:
    path = tmp_path / "focus.json"
    clock = FakeClock(T0 + timedelta(seconds=5))
    state = FocusState(path, now=clock)

    _start(state)

    assert _read(path) == {
        "version": 1,
        "updated_at": "2027-01-02T17:10:05+00:00",
        "sessions": [
            {
                "id": "412",
                "mode": "voice",
                "state": "active",
                "guild_id": "222",
                "text_channel_id": "333",
                "facilitator": "Alice",
                "participants": 3,
                "intention": "finish the changelog",
                "started_at": "2027-01-02T17:10:00+00:00",
                "ends_at": "2027-01-02T18:00:00+00:00",
                "ended_at": None,
                "status": None,
            }
        ],
        "break": None,
    }


def test_non_utc_timestamps_are_written_as_utc(tmp_path: Path) -> None:
    path = tmp_path / "focus.json"
    state = FocusState(path, now=FakeClock())
    plus_two = timezone(timedelta(hours=2))

    _start(state, started_at=datetime(2027, 1, 2, 19, 10, tzinfo=plus_two))

    assert _read(path)["sessions"][0]["started_at"] == "2027-01-02T17:10:00+00:00"


def test_followup_then_ended_records_state_ended_at_and_status(
    tmp_path: Path,
) -> None:
    path = tmp_path / "focus.json"
    clock = FakeClock()
    state = FocusState(path, now=clock)
    _start(state)

    state.session_followup(412)
    assert _read(path)["sessions"][0]["state"] == "followup"

    clock.now = T0 + timedelta(minutes=53)
    state.session_ended(412, "completed")
    entry = _read(path)["sessions"][0]
    assert entry["state"] == "ended"
    assert entry["ended_at"] == "2027-01-02T18:03:00+00:00"
    assert entry["status"] == "completed"


def test_ending_a_session_the_file_never_showed_writes_nothing(
    tmp_path: Path,
) -> None:
    path = tmp_path / "focus.json"
    state = FocusState(path, now=FakeClock())

    state.session_ended(7, "cancelled")
    state.session_followup(7)

    assert not path.exists()


def test_second_end_keeps_the_first_status(tmp_path: Path) -> None:
    path = tmp_path / "focus.json"
    clock = FakeClock()
    state = FocusState(path, now=clock)
    _start(state)
    state.session_ended(412, "cancelled")

    clock.now = T0 + timedelta(minutes=5)
    state.session_ended(412, "completed")

    entry = _read(path)["sessions"][0]
    assert entry["status"] == "cancelled"
    assert entry["ended_at"] == "2027-01-02T17:10:00+00:00"


def test_late_joiner_counted_once_and_handoff_renames_facilitator(
    tmp_path: Path,
) -> None:
    path = tmp_path / "focus.json"
    state = FocusState(path, now=FakeClock())
    _start(state, participant_ids=["111"])

    state.participant_joined(412, "112")
    state.participant_joined(412, "112")
    state.participant_joined(412, "111")
    state.facilitator_changed(412, "Bob")

    entry = _read(path)["sessions"][0]
    assert entry["participants"] == 2
    assert entry["facilitator"] == "Bob"


def test_break_shape_and_clear(tmp_path: Path) -> None:
    path = tmp_path / "focus.json"
    state = FocusState(path, now=FakeClock())

    state.break_started(
        333, started_at=T0, ends_at=T0 + timedelta(minutes=10), long=True
    )
    assert _read(path)["break"] == {
        "started_at": "2027-01-02T17:10:00+00:00",
        "ends_at": "2027-01-02T17:20:00+00:00",
        "long": True,
    }

    state.break_ended(333)
    assert _read(path)["break"] is None


def test_two_channel_breaks_show_the_one_ending_last(tmp_path: Path) -> None:
    path = tmp_path / "focus.json"
    state = FocusState(path, now=FakeClock())

    state.break_started(1, started_at=T0, ends_at=T0 + timedelta(minutes=10), long=True)
    state.break_started(2, started_at=T0, ends_at=T0 + timedelta(minutes=5), long=False)
    assert _read(path)["break"]["long"] is True

    state.break_ended(1)
    assert _read(path)["break"]["long"] is False


# ---------------------------------------------------------------------------
# Feature off
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", [None, ""])
def test_feature_off_never_writes(tmp_path: Path, path: str | None) -> None:
    with patch.object(focus_state, "write_atomically") as mock_write:
        state = FocusState(path, now=FakeClock())
        state.reset_at_startup()
        _start(state)
        state.participant_joined(412, "999")
        state.facilitator_changed(412, "Bob")
        state.session_followup(412)
        state.session_ended(412, "completed")
        state.break_started(1, started_at=T0, ends_at=T0, long=False)
        state.break_ended(1)

    assert state.enabled is False
    mock_write.assert_not_called()
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# Atomic write and failures
# ---------------------------------------------------------------------------


def test_write_creates_parent_dirs_and_leaves_no_temp_file(tmp_path: Path) -> None:
    path = tmp_path / "a" / "b" / "focus.json"
    state = FocusState(path, now=FakeClock())

    with patch.object(
        focus_state.os, "replace", wraps=focus_state.os.replace
    ) as spy_replace:
        _start(state)

    spy_replace.assert_called_once()
    tmp_name, target = spy_replace.call_args.args
    assert Path(tmp_name).parent == path.parent
    assert Path(target) == path
    assert [p.name for p in path.parent.iterdir()] == ["focus.json"]


def test_failed_replace_keeps_old_file_and_logs_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "focus.json"
    state = FocusState(path, now=FakeClock())
    _start(state)
    before = path.read_text(encoding="utf-8")

    with (
        patch.object(focus_state.os, "replace", side_effect=OSError("disk full")),
        caplog.at_level(logging.WARNING, logger="app.focus_state"),
    ):
        state.session_followup(412)  # must not raise

    assert path.read_text(encoding="utf-8") == before
    assert [p.name for p in tmp_path.iterdir()] == ["focus.json"]
    assert "Failed to write focus status file" in caplog.text
    assert "disk full" in caplog.text


def test_unwritable_directory_is_swallowed_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    state = FocusState(blocker / "focus.json", now=FakeClock())

    with caplog.at_level(logging.WARNING, logger="app.focus_state"):
        _start(state)

    assert "Failed to write focus status file" in caplog.text


# ---------------------------------------------------------------------------
# Pruning
# ---------------------------------------------------------------------------


def test_ended_session_pruned_after_retention_on_next_write(
    tmp_path: Path,
) -> None:
    path = tmp_path / "focus.json"
    clock = FakeClock()
    state = FocusState(path, now=clock)
    _start(state, session_id=1)
    state.session_ended(1, "completed")
    retention = timedelta(hours=FOCUS_STATE_ENDED_RETENTION_HOURS)

    clock.now = T0 + retention
    _start(state, session_id=2)
    assert [s["id"] for s in _read(path)["sessions"]] == ["1", "2"]

    clock.now = T0 + retention + timedelta(seconds=1)
    state.session_followup(2)
    assert [s["id"] for s in _read(path)["sessions"]] == ["2"]


def test_active_sessions_are_never_pruned(tmp_path: Path) -> None:
    path = tmp_path / "focus.json"
    clock = FakeClock()
    state = FocusState(path, now=clock)
    _start(state)

    clock.now = T0 + timedelta(hours=FOCUS_STATE_ENDED_RETENTION_HOURS * 2)
    state.break_started(1, started_at=clock.now, ends_at=clock.now, long=False)

    assert _read(path)["sessions"][0]["state"] == "active"


# ---------------------------------------------------------------------------
# Startup reset
# ---------------------------------------------------------------------------


def test_startup_reset_drops_live_rows_and_keeps_recent_ended(
    tmp_path: Path,
) -> None:
    path = tmp_path / "focus.json"
    clock = FakeClock()
    previous = FocusState(path, now=clock)
    _start(previous, session_id=1)
    previous.session_ended(1, "completed")
    _start(previous, session_id=2)
    previous.session_followup(2)
    _start(previous, session_id=3)
    previous.break_started(333, started_at=T0, ends_at=T0, long=False)
    ended_before = _read(path)["sessions"][0]

    clock.now = T0 + timedelta(hours=1)
    FocusState(path, now=clock).reset_at_startup()

    data = _read(path)
    assert data["sessions"] == [ended_before]
    assert data["break"] is None
    assert data["updated_at"] == "2027-01-02T18:10:00+00:00"


def test_startup_reset_prunes_expired_ended_rows(tmp_path: Path) -> None:
    path = tmp_path / "focus.json"
    clock = FakeClock()
    previous = FocusState(path, now=clock)
    _start(previous)
    previous.session_ended(412, "crashed")

    clock.now = T0 + timedelta(hours=FOCUS_STATE_ENDED_RETENTION_HOURS, seconds=1)
    FocusState(path, now=clock).reset_at_startup()

    assert _read(path)["sessions"] == []


def test_startup_reset_without_a_file_writes_an_empty_one(tmp_path: Path) -> None:
    path = tmp_path / "focus.json"

    FocusState(path, now=FakeClock()).reset_at_startup()

    assert _read(path) == {
        "version": 1,
        "updated_at": "2027-01-02T17:10:00+00:00",
        "sessions": [],
        "break": None,
    }


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        '{"version": 1}',
        '{"sessions": [{"state": "ended", "id": "1"}]}',
        '{"sessions": [{"state": "ended", "id": "1", "mode": "voice",'
        ' "guild_id": "2", "text_channel_id": "3", "facilitator": null,'
        ' "participants": 1, "intention": null, "started_at": "yesterday",'
        ' "ends_at": null, "ended_at": null, "status": "completed"}]}',
    ],
)
def test_startup_reset_with_corrupt_file_starts_fresh_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, content: str
) -> None:
    path = tmp_path / "focus.json"
    path.write_text(content, encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="app.focus_state"):
        FocusState(path, now=FakeClock()).reset_at_startup()

    assert "corrupt" in caplog.text
    assert _read(path)["sessions"] == []
