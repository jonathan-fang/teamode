"""Tests for stuck-session prevention and recovery.

Covers:
  - A countdown tick that raises or hangs never escapes to run_countdown.
  - A countdown that fails anyway still ends the session.
  - The start guard ends a session stuck ACTIVE so a new one can start.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
import pytest

from app.constants import (
    MSG_SESSION_ACTIVE,
    STALE_SESSION_ENDED,
    STALE_SESSION_GRACE_SECONDS,
)
from app.db import init_db
from app.discord_bot import TeaModeBot
from app.discord_bot.views import IntentionModal, _EditState, _now
from app.session import SessionMode, SessionRegistry, SessionState
from tests.runtime_helpers import must, sess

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
def bot(conn: sqlite3.Connection, registry: SessionRegistry) -> TeaModeBot:
    return TeaModeBot(conn=conn, registry=registry)


CHANNEL_ID = 444


def _seed_active(
    registry: SessionRegistry, bot: TeaModeBot, *, duration_minutes: int = 25
) -> tuple[int, AsyncMock]:
    """Create an ACTIVE Groove session with a fake timer message."""
    session = registry.create_pending_session(
        guild_id="222",
        text_channel_id=str(CHANNEL_ID),
        voice_channel_id=str(CHANNEL_ID),
        facilitator_id="111",
        mode=SessionMode.GROOVE,
    )
    sid = session.session_id
    registry.set_duration(session_id=sid, duration_minutes=duration_minutes)
    registry.set_intention(session_id=sid, intention="focus")
    registry.mark_active(session_id=sid)
    fake_msg = AsyncMock(spec=discord.Message)
    fake_msg.embeds = []
    bot._rt.session(sid).edit_state = _EditState(message=fake_msg)
    return sid, fake_msg


async def _finished_task() -> asyncio.Task[None]:
    async def _noop() -> None:
        return None

    task = asyncio.create_task(_noop())
    await task
    return task


def _make_text_interaction() -> MagicMock:
    inter = AsyncMock()
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = CHANNEL_ID
    inter.channel = channel
    inter.channel_id = CHANNEL_ID
    inter.guild_id = 222
    user = MagicMock(spec=discord.Member)
    user.id = 999
    user.voice = None
    inter.user = user
    inter.response = AsyncMock()
    return inter


# ---------------------------------------------------------------------------
# Tick failures never escape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tick_swallows_network_error(
    bot: TeaModeBot, registry: SessionRegistry
) -> None:
    """A non-HTTPException from the timer edit is logged, not raised."""
    sid, fake_msg = _seed_active(registry, bot)
    fake_msg.edit.side_effect = aiohttp.ClientOSError(104, "Connection reset")

    await bot._on_countdown_tick(sid, seconds_remaining=30)

    fake_msg.edit.assert_awaited_once()


@pytest.mark.asyncio
async def test_tick_times_out_when_edit_hangs(
    bot: TeaModeBot, registry: SessionRegistry
) -> None:
    """A hung timer edit is abandoned so the countdown keeps going."""
    sid, fake_msg = _seed_active(registry, bot)
    never = asyncio.Event()

    async def _hang(**_kwargs: object) -> None:
        await never.wait()

    fake_msg.edit.side_effect = _hang

    with patch("app.discord_bot.timer.TICK_TIMEOUT_SECONDS", 0.01):
        await bot._on_countdown_tick(sid, seconds_remaining=30)

    # The edit lock is released, so the next edit is not skipped.
    assert not must(sess(bot, sid).edit_state).lock.locked()


@pytest.mark.asyncio
async def test_tick_cancellation_propagates(
    bot: TeaModeBot, registry: SessionRegistry
) -> None:
    """Cancelling the countdown still cancels a tick in flight."""
    sid, fake_msg = _seed_active(registry, bot)
    started = asyncio.Event()

    async def _hang(**_kwargs: object) -> None:
        started.set()
        await asyncio.Event().wait()

    fake_msg.edit.side_effect = _hang
    task = asyncio.create_task(bot._on_countdown_tick(sid, seconds_remaining=30))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


# ---------------------------------------------------------------------------
# A failed countdown still ends the session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_countdown_still_runs_end_of_session(
    bot: TeaModeBot, registry: SessionRegistry
) -> None:
    session = registry.create_pending_session(
        guild_id="222",
        text_channel_id=str(CHANNEL_ID),
        voice_channel_id=str(CHANNEL_ID),
        facilitator_id="111",
        mode=SessionMode.GROOVE,
    )
    sid = session.session_id
    registry.set_duration(session_id=sid, duration_minutes=25)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = CHANNEL_ID
    channel.send = AsyncMock(return_value=AsyncMock())
    modal = IntentionModal(bot=bot, session_id=sid, channel=channel)
    inter = AsyncMock()
    inter.response = AsyncMock()

    with (
        patch(
            "app.discord_bot.views.session_module.run_countdown",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
        patch.object(bot, "_run_end_of_session", new=AsyncMock()) as mock_end,
    ):
        await modal.on_submit(inter)
        await must(sess(bot, sid).countdown_task)

    assert must(registry.get(sid)).state == SessionState.FOLLOWUP
    mock_end.assert_awaited_once()


# ---------------------------------------------------------------------------
# Stale detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_active_with_finished_countdown_is_stale(
    bot: TeaModeBot, registry: SessionRegistry
) -> None:
    sid, _ = _seed_active(registry, bot)
    bot._rt.session(sid).countdown_task = await _finished_task()

    assert bot._is_stale(must(registry.get(sid)), _now())


@pytest.mark.asyncio
async def test_active_past_deadline_is_stale(
    bot: TeaModeBot, registry: SessionRegistry
) -> None:
    sid, _ = _seed_active(registry, bot, duration_minutes=25)
    started_at = must(sess(bot, sid).edit_state).started_at
    session = must(registry.get(sid))
    on_time = started_at + timedelta(minutes=25, seconds=STALE_SESSION_GRACE_SECONDS)

    assert not bot._is_stale(session, on_time)
    assert bot._is_stale(session, on_time + timedelta(seconds=1))


@pytest.mark.asyncio
async def test_running_active_session_is_not_stale(
    bot: TeaModeBot, registry: SessionRegistry
) -> None:
    sid, _ = _seed_active(registry, bot)
    bot._rt.session(sid).countdown_task = asyncio.create_task(asyncio.sleep(60))
    try:
        assert not bot._is_stale(must(registry.get(sid)), _now())
    finally:
        must(sess(bot, sid).countdown_task).cancel()


def test_pending_session_is_never_stale(
    bot: TeaModeBot, registry: SessionRegistry
) -> None:
    session = registry.create_pending_session(
        guild_id="222",
        text_channel_id=str(CHANNEL_ID),
        voice_channel_id=str(CHANNEL_ID),
        facilitator_id="111",
    )

    assert not bot._is_stale(session, _now() + timedelta(days=1))


# ---------------------------------------------------------------------------
# Start guard ends a stuck session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_guard_ends_stuck_session(
    bot: TeaModeBot, registry: SessionRegistry
) -> None:
    sid, fake_msg = _seed_active(registry, bot)
    bot._rt.session(sid).countdown_task = await _finished_task()
    inter = _make_text_interaction()

    with patch.object(bot, "_on_session_terminal", new=AsyncMock()) as mock_term:
        target = bot._check_start_guards(inter, SessionMode.GROOVE)
        # Let the background teardown run.
        for _ in range(5):
            await asyncio.sleep(0)

    assert not isinstance(target, str)
    assert must(registry.get(sid)).state == SessionState.CANCELLED
    assert registry.find_active_in_text_channel(str(CHANNEL_ID)) is None
    fake_msg.edit.assert_awaited_once()
    assert fake_msg.edit.call_args.kwargs["content"] == STALE_SESSION_ENDED
    mock_term.assert_awaited_once_with(sid)


@pytest.mark.asyncio
async def test_start_guard_still_refuses_live_session(
    bot: TeaModeBot, registry: SessionRegistry
) -> None:
    sid, fake_msg = _seed_active(registry, bot)
    bot._rt.session(sid).countdown_task = asyncio.create_task(asyncio.sleep(60))
    inter = _make_text_interaction()

    try:
        target = bot._check_start_guards(inter, SessionMode.GROOVE)
    finally:
        must(sess(bot, sid).countdown_task).cancel()

    assert target == MSG_SESSION_ACTIVE
    assert must(registry.get(sid)).state == SessionState.ACTIVE
    fake_msg.edit.assert_not_called()
