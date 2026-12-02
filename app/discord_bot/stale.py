"""Ending a stuck session so a new one can start in its channel.

A session is stuck when it is still ACTIVE but nothing will ever end it:
its countdown task has finished (or vanished) without moving it on, or it
is well past its scheduled end. Without this, the start guard refuses
every new session in that channel until the bot restarts.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import discord

from app import voice
from app.constants import STALE_SESSION_ENDED, STALE_SESSION_GRACE_SECONDS
from app.discord_bot.runtime import RuntimeStore
from app.discord_bot.tasks import spawn_logged
from app.discord_bot.views import COLORS, _EditState, _now
from app.session import Session, SessionRegistry, SessionState

logger = logging.getLogger(__name__)


class StaleSessionMixin:
    """Stuck-session detection and teardown, mixed into :class:`TeaModeBot`."""

    # Attributes provided by TeaModeBot.__init__ — declared here so pyright
    # can type-check the mixin's own methods in isolation.
    _registry: SessionRegistry
    _rt: RuntimeStore

    if TYPE_CHECKING:
        # Provided by LifecycleMixin / BreakMixin — type-checking only.
        async def _on_session_terminal(
            self, session_id: int, *, delete_setup_messages: bool = True
        ) -> None: ...
        def _reset_streak(self, channel_id: int) -> None: ...

    def _is_stale(self, session: Session, now: datetime) -> bool:
        """Whether *session* is ACTIVE but will never end on its own."""
        if session.state != SessionState.ACTIVE:
            return False
        runtime = self._rt.peek_session(session.session_id)
        if runtime is None:
            return True
        task = runtime.countdown_task
        if task is not None and task.done():
            return True
        edit_state = runtime.edit_state
        if edit_state is None or session.duration_minutes is None:
            return False
        deadline = edit_state.started_at + timedelta(
            minutes=session.duration_minutes, seconds=STALE_SESSION_GRACE_SECONDS
        )
        return now > deadline

    def _end_stale_session(self, channel_id: int) -> None:
        """End the session in *channel_id* if it is stuck.

        The state change (status='cancelled', channel freed) happens before
        returning, so the caller's start guard sees a free channel. The
        Discord-side cleanup runs in the background, so the interaction
        that triggered this still gets its response in time.
        """
        session = self._registry.find_active_in_text_channel(str(channel_id))
        if session is None or not self._is_stale(session, _now()):
            return
        session_id = session.session_id
        logger.warning(
            "Session %s in channel %s is stuck ACTIVE — ending it",
            session_id,
            channel_id,
        )

        countdown_task = voice_client = edit_state = None
        runtime = self._rt.peek_session(session_id)
        if runtime is not None:
            countdown_task, runtime.countdown_task = runtime.countdown_task, None
            voice_client, runtime.voice_client = runtime.voice_client, None
            edit_state, runtime.edit_state = runtime.edit_state, None
        if countdown_task is not None and not countdown_task.done():
            countdown_task.cancel()

        try:
            self._registry.mark_cancelled(session_id=session_id)
        except Exception:  # broad on purpose: the channel must still be freed
            logger.exception("Failed to mark stuck session %s cancelled", session_id)
        self._reset_streak(channel_id)

        spawn_logged(
            self._tear_down_stale_session(
                session_id, countdown_task, voice_client, edit_state
            ),
            name=f"stale-session-teardown:{session_id}",
        )

    async def _tear_down_stale_session(
        self,
        session_id: int,
        countdown_task: asyncio.Task[None] | None,
        voice_client: discord.VoiceClient | None,
        edit_state: _EditState | None,
    ) -> None:
        """Discord-side cleanup for a stuck session: freeze its timer
        message, leave voice, and drop its runtime and setup messages."""
        if countdown_task is not None:
            try:
                await countdown_task
            except (asyncio.CancelledError, Exception):
                pass  # tearing the session down anyway

        if edit_state is not None:
            frozen_embed: discord.Embed | None = None
            if edit_state.message.embeds:
                frozen_embed = edit_state.message.embeds[0].copy()
                frozen_embed.color = COLORS["crashed"]
            try:
                await edit_state.message.edit(
                    content=STALE_SESSION_ENDED, embed=frozen_embed
                )
            except Exception:  # broad on purpose: the steps below must run
                logger.exception(
                    "Failed to edit timer message of stuck session %s", session_id
                )

        if voice_client is not None:
            try:
                await voice.disconnect(voice_client)
            except Exception:  # broad on purpose: terminal cleanup must run
                logger.exception(
                    "Failed to disconnect voice for stuck session %s", session_id
                )

        await self._on_session_terminal(session_id)
