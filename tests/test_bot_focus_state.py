"""The bot's hooks into the focus status file (app/focus_state.py).

Each test drives a real bot handler and asserts on the JSON file written
to ``tmp_path`` — session active (voice and Groove), follow-up, every
terminal path, late joiners, handoff, and break start / end / cancel.
No live gateway, real sleep, or ffmpeg.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from app.db import init_db
from app.discord_bot import TeaModeBot
from app.discord_bot.breaks import _ChainState
from app.discord_bot.views import IntentionModal
from app.focus_state import FocusState
from app.session import SessionMode, SessionRegistry

T0 = datetime(2027, 1, 2, 17, 10, tzinfo=timezone.utc)
FOCUS_NOW = datetime(2027, 1, 2, 18, 3, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def conn() -> sqlite3.Connection:
    return init_db(":memory:")


@pytest.fixture()
def registry(conn: sqlite3.Connection) -> SessionRegistry:
    return SessionRegistry(conn)


@pytest.fixture()
def focus_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "focus.json"


@pytest.fixture()
def bot(
    conn: sqlite3.Connection, registry: SessionRegistry, focus_path: Path
) -> TeaModeBot:
    return TeaModeBot(
        conn=conn,
        registry=registry,
        focus_state=FocusState(focus_path, now=lambda: FOCUS_NOW),
    )


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _member(user_id: int, name: str = "", *, is_bot: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = is_bot
    member.mention = f"<@{user_id}>"
    member.display_name = name or f"user{user_id}"
    return member


def _seed_pending(
    registry: SessionRegistry,
    *,
    mode: SessionMode = SessionMode.VOICE,
    duration_minutes: int = 25,
) -> int:
    session = registry.create_pending_session(
        guild_id="222",
        text_channel_id="333",
        voice_channel_id="333",
        facilitator_id="111",
        mode=mode,
    )
    registry.set_duration(
        session_id=session.session_id, duration_minutes=duration_minutes
    )
    return session.session_id


def _capture_tasks() -> tuple[list[Any], Any]:
    """Capture spawn_logged coroutines instead of scheduling them."""
    captured: list[Any] = []

    def _side_effect(coro: Any, *, name: str) -> MagicMock:
        captured.append(coro)
        task = MagicMock()
        task.done = MagicMock(return_value=False)
        return task

    return captured, _side_effect


async def _activate(
    bot: TeaModeBot,
    session_id: int,
    channel: Any,
    *,
    intention: str = "finish the changelog",
) -> list[Any]:
    """Submit the intention modal; return the captured background tasks."""
    timer_message = AsyncMock()
    timer_message.id = 9000
    channel.send = AsyncMock(return_value=timer_message)
    modal = IntentionModal(bot=bot, session_id=session_id, channel=channel)
    text_input = modal.intention_field.component
    assert isinstance(text_input, discord.ui.TextInput)
    text_input._value = intention

    inter = AsyncMock()
    inter.user = _member(111, "Alice")

    captured, side_effect = _capture_tasks()
    with (
        patch("app.discord_bot.views.voice.connect", new=AsyncMock()),
        patch("app.discord_bot.views._now", return_value=T0),
        patch("app.discord_bot.views.spawn_logged", side_effect=side_effect),
    ):
        await modal.on_submit(inter)
    return captured


def _voice_channel(members: list[MagicMock]) -> MagicMock:
    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = 333
    channel.members = members
    return channel


async def _activate_voice(bot: TeaModeBot, registry: SessionRegistry) -> int:
    session_id = _seed_pending(registry)
    channel = _voice_channel(
        [_member(111, "Alice"), _member(112), _member(999, is_bot=True)]
    )
    for coro in await _activate(bot, session_id, channel):
        coro.close()
    return session_id


# ---------------------------------------------------------------------------
# Session active / follow-up / terminal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_voice_session_active_is_written(
    bot: TeaModeBot, registry: SessionRegistry, focus_path: Path
) -> None:
    session_id = await _activate_voice(bot, registry)

    data = _read(focus_path)
    assert data["break"] is None
    assert data["sessions"] == [
        {
            "id": str(session_id),
            "mode": "voice",
            "state": "active",
            "guild_id": "222",
            "text_channel_id": "333",
            "facilitator": "Alice",
            "participants": 2,
            "intention": "finish the changelog",
            "started_at": "2027-01-02T17:10:00+00:00",
            "ends_at": "2027-01-02T17:35:00+00:00",
            "ended_at": None,
            "status": None,
        }
    ]


@pytest.mark.asyncio
async def test_groove_session_active_is_written_with_one_participant(
    bot: TeaModeBot, registry: SessionRegistry, focus_path: Path
) -> None:
    session_id = _seed_pending(registry, mode=SessionMode.GROOVE)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 333

    for coro in await _activate(bot, session_id, channel, intention="  "):
        coro.close()

    entry = _read(focus_path)["sessions"][0]
    assert entry["mode"] == "groove"
    assert entry["state"] == "active"
    assert entry["participants"] == 1
    assert entry["intention"] is None  # blank intention → null


@pytest.mark.asyncio
async def test_countdown_end_writes_followup(
    bot: TeaModeBot, registry: SessionRegistry, focus_path: Path
) -> None:
    session_id = _seed_pending(registry)
    channel = _voice_channel([_member(111, "Alice")])
    captured = await _activate(bot, session_id, channel)
    assert len(captured) == 1

    with (
        patch("app.discord_bot.views.session_module.run_countdown", new=AsyncMock()),
        patch.object(bot, "_run_end_of_session", new=AsyncMock()),
    ):
        await captured[0]

    assert _read(focus_path)["sessions"][0]["state"] == "followup"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "followup_timeout", "cancelled"])
async def test_terminal_writes_ended_with_status(
    bot: TeaModeBot,
    registry: SessionRegistry,
    focus_path: Path,
    status: str,
) -> None:
    session_id = await _activate_voice(bot, registry)
    if status == "cancelled":
        registry.mark_cancelled(session_id=session_id)
    else:
        registry.mark_followup(session_id=session_id)
        if status == "completed":
            registry.mark_completed(
                session_id=session_id, completed_intention=1, followup_note=None
            )
        else:
            registry.mark_followup_timeout(session_id=session_id)

    await bot._on_session_terminal(session_id)

    entry = _read(focus_path)["sessions"][0]
    assert entry["state"] == "ended"
    assert entry["status"] == status
    assert entry["ended_at"] == "2027-01-02T18:03:00+00:00"


@pytest.mark.asyncio
async def test_session_cancelled_before_timer_never_appears(
    bot: TeaModeBot, registry: SessionRegistry, focus_path: Path
) -> None:
    session_id = _seed_pending(registry)
    registry.mark_cancelled(session_id=session_id)

    await bot._on_session_terminal(session_id)

    assert not focus_path.exists()


@pytest.mark.asyncio
async def test_late_joiner_and_auto_handoff_update_the_file(
    bot: TeaModeBot, registry: SessionRegistry, focus_path: Path
) -> None:
    session_id = await _activate_voice(bot, registry)

    bot._on_voice_join(_member(113), 333)
    session = registry.get(session_id)
    assert session is not None
    await bot._auto_handoff(session, _member(112, "Bob"))

    entry = _read(focus_path)["sessions"][0]
    assert entry["participants"] == 3
    assert entry["facilitator"] == "Bob"


@pytest.mark.asyncio
async def test_write_failure_does_not_break_activation(
    bot: TeaModeBot,
    registry: SessionRegistry,
    focus_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_id = _seed_pending(registry)
    channel = _voice_channel([_member(111, "Alice")])

    with patch("app.focus_state.os.replace", side_effect=OSError("read-only")):
        for coro in await _activate(bot, session_id, channel):
            coro.close()

    session = registry.get(session_id)
    assert session is not None
    assert session.state.value == "active"
    channel.send.assert_awaited_once()  # timer message still posted
    assert "Failed to write focus status file" in caplog.text
    assert not focus_path.exists()


# ---------------------------------------------------------------------------
# Breaks
# ---------------------------------------------------------------------------


def _break_channel() -> MagicMock:
    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = 333
    started = AsyncMock(spec=discord.Message)
    started.id = 8000
    channel.send = AsyncMock(return_value=started)
    channel.get_partial_message = MagicMock(return_value=AsyncMock())
    return channel


def _install_client(bot: TeaModeBot, channel: Any) -> None:
    fake_client = MagicMock(spec=discord.Client)
    fake_client.user = _member(1, is_bot=True)
    fake_client.get_channel = MagicMock(return_value=channel)
    vars(bot)["client"] = fake_client


def _break_click(channel: Any, custom_id: str) -> Any:
    inter = AsyncMock()
    inter.type = discord.InteractionType.component
    inter.data = {"custom_id": custom_id}
    inter.channel = channel
    inter.channel_id = channel.id
    user = _member(111)
    voice_state = MagicMock()
    voice_state.channel = channel
    user.voice = voice_state
    inter.user = user
    inter.response = AsyncMock()
    return inter


async def _start_break(bot: TeaModeBot, channel: Any, custom_id: str) -> None:
    bot._rt.channel(333).chain = _ChainState(
        session_id=42, channel_id=333, message_id=555, kind="chain"
    )
    captured, side_effect = _capture_tasks()
    with (
        patch("app.discord_bot.breaks._now", return_value=T0),
        patch(
            "app.discord_bot.breaks.voice.connect",
            new=AsyncMock(return_value=MagicMock(spec=discord.VoiceClient)),
        ),
        patch("app.discord_bot.breaks.spawn_logged", side_effect=side_effect),
    ):
        await bot.on_interaction(_break_click(channel, custom_id))
    for coro in captured:
        coro.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("custom_id", "minutes", "is_long"),
    [("teamode:42:break", 5, False), ("teamode:42:break:long", 10, True)],
)
async def test_break_start_is_written(
    bot: TeaModeBot,
    focus_path: Path,
    custom_id: str,
    minutes: int,
    is_long: bool,
) -> None:
    channel = _break_channel()
    _install_client(bot, channel)

    await _start_break(bot, channel, custom_id)

    assert _read(focus_path)["break"] == {
        "started_at": "2027-01-02T17:10:00+00:00",
        "ends_at": (T0 + timedelta(minutes=minutes)).isoformat(),
        "long": is_long,
    }


@pytest.mark.asyncio
async def test_break_cancel_clears_the_break(bot: TeaModeBot, focus_path: Path) -> None:
    channel = _break_channel()
    _install_client(bot, channel)
    await _start_break(bot, channel, "teamode:42:break")

    with patch("app.discord_bot.breaks.voice.disconnect", new=AsyncMock()):
        await bot._cancel_break(333)

    assert _read(focus_path)["break"] is None


@pytest.mark.asyncio
async def test_break_end_clears_the_break(bot: TeaModeBot, focus_path: Path) -> None:
    channel = _break_channel()
    _install_client(bot, channel)
    await _start_break(bot, channel, "teamode:42:break")
    assert _read(focus_path)["break"] is not None

    captured, side_effect = _capture_tasks()
    with (
        patch("app.discord_bot.breaks.asyncio.sleep", new=AsyncMock()),
        patch("app.discord_bot.breaks.voice.connect", new=AsyncMock()),
        patch(
            "app.discord_bot.breaks.voice.play_reverie_then_disconnect",
            new=AsyncMock(return_value=True),
        ),
        patch("app.discord_bot.breaks.spawn_logged", side_effect=side_effect),
    ):
        await bot._run_break(channel_id=333, session_id=42, voice_channel=channel)
    for coro in captured:
        coro.close()

    assert _read(focus_path)["break"] is None
