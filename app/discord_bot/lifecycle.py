"""End-of-session sequence, follow-up reactions, and solo-grace/handoff voice events."""

from __future__ import annotations

import asyncio
import logging
import random
import sqlite3
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING

import discord

from app import local_audio, timer_format, voice
from app.db import CrashedSession
from app.config import TEAMODE_TIMEZONE
from app.constants import (
    AUTO_HANDOFF_ANNOUNCE,
    CRASH_CLEANUP_INTERVAL_SECONDS,
    END_EMBED_BODY,
    END_EMBED_TITLE,
    END_OF_SESSION_MENTION,
    END_OF_SESSION_NO_MENTION,
    FOLLOWUP_PROMPT,
    FOLLOWUP_TIMEOUT_SECONDS,
    FOLLOWUP_WHY_PROMPT,
    GROOVE_END_PING,
    MSG_PENDING_EXPIRED,
    PENDING_TIMEOUT_SECONDS,
    REFLECT_EMBED_DESCRIPTION,
    REFLECT_EMBED_TITLE,
    SESSION_RECORD_INTERRUPTED,
    SOLO_GRACE_ENDED,
    SOLO_GRACE_SECONDS,
    VOICE_STATUS_CANCELLED,
    VOICE_STATUS_FINISHED,
)
from app.discord_bot.messages import best_effort
from app.discord_bot.runtime import RuntimeStore
from app.discord_bot.tasks import spawn_logged
from app.discord_bot.views import (
    COLORS,
    VoiceMembersChannel,
    _build_interrupted_record_content,
    _build_session_record_content,
    _build_timer_view,
    _build_welcome_embed,
    _now,
)
from app.focus_state import FocusState
from app.session import Session, SessionMode, SessionRegistry, SessionState

logger = logging.getLogger(__name__)


class LifecycleMixin:
    """End-of-session sequence, follow-up reactions, and voice-state handling.

    Mixed into :class:`TeaModeBot`.
    """

    # Attributes provided by TeaModeBot.__init__ — declared here so pyright
    # can type-check the mixin's own methods in isolation.
    client: discord.Client
    _registry: SessionRegistry
    _rt: RuntimeStore
    _focus: FocusState

    if TYPE_CHECKING:
        # Provided by BreakMixin — declared here, type-checking only, so
        # pyright can check this mixin's own methods in isolation.
        async def _post_chain_prompt(
            self, session_id: int, text_channel_id: str, *, chained: bool
        ) -> None: ...

        def _reset_streak(self, channel_id: int) -> None: ...

    # ------------------------------------------------------------------
    # Voice channel status
    # ------------------------------------------------------------------

    async def _set_voice_status(
        self, voice_channel_or_id: discord.VoiceChannel | int, status: str
    ) -> None:
        """Set *voice_channel_or_id*'s voice channel status to *status*.

        Accepts either a resolved ``discord.VoiceChannel`` or a channel id
        (resolved here via ``self.client.get_channel`` and narrowed to
        ``VoiceChannel``). Never raises: a missing/non-voice channel, a
        missing permission (``discord.Forbidden``), or any other
        ``discord.HTTPException`` is logged at WARNING and swallowed so a
        status update never breaks the session flow. A successful update is
        logged at INFO.

        Discord requires the **Manage Channels** permission to set a voice
        channel's status when the bot is not connected to that channel; with
        only **Set Voice Channel Status**, it can set the status only while
        connected. Callers therefore only invoke this while Ocha is in the
        voice channel (Timer on activation, Finished before disconnect,
        Cancelled on solo-grace timeout before disconnecting).
        """
        if isinstance(voice_channel_or_id, discord.VoiceChannel):
            channel = voice_channel_or_id
        else:
            resolved = self.client.get_channel(voice_channel_or_id)
            if not isinstance(resolved, discord.VoiceChannel):
                logger.warning(
                    "Channel %s is not a VoiceChannel — skipping voice status %r",
                    voice_channel_or_id,
                    status,
                )
                return
            channel = resolved

        try:
            await channel.edit(status=status)
        except discord.Forbidden:
            logger.warning(
                "Missing permission to set voice status %r on channel %s",
                status,
                channel.id,
            )
            return
        except discord.HTTPException:
            logger.warning(
                "Failed to set voice status %r on channel %s", status, channel.id
            )
            return
        logger.info("Set voice status on channel %s to %r", channel.id, status)

    # ------------------------------------------------------------------
    # Centralized terminal-state cleanup
    # ------------------------------------------------------------------

    async def _on_session_terminal(
        self,
        session_id: int,
        *,
        delete_setup_messages: bool = True,
    ) -> None:
        """Drop *session_id*'s runtime (cancelling its background tasks) and
        (usually) delete its setup messages.

        Called at every terminal transition. ``delete_setup_messages=True``
        (the default) deletes the welcome, Set-Intention, and (if it
        fired) wrap-up nudge messages via the channel — used by every
        terminal path except pending expiry, which edits the welcome
        message in place instead and passes
        ``delete_setup_messages=False``. Idempotent: a second call finds no
        runtime and does nothing.

        Voice status is not set here: it can only be set while Ocha is
        connected to the voice channel (see ``_set_voice_status``), and by
        the time a session reaches a terminal state the bot has either
        already disconnected or never connected. Callers that need a status
        set on the way to a terminal state (Finished, solo-grace Cancelled)
        set it themselves before disconnecting.

        Also marks the session ended in the focus status file (a no-op for
        one the file never showed, or already ended).
        """
        session = self._registry.get(session_id)
        if session is not None:
            self._focus.session_ended(session_id, session.state.value)

        runtime = self._rt.pop_session(session_id)
        if runtime is None:
            return
        runtime.cancel_tasks(keep=asyncio.current_task())

        setup = runtime.setup
        if not delete_setup_messages or setup is None:
            return

        channel = self.client.get_channel(setup.channel_id)
        if not isinstance(channel, (discord.VoiceChannel, discord.TextChannel)):
            logger.warning(
                "Channel %s for session %s is not a voice or text channel —"
                " skipping setup-message deletion",
                setup.channel_id,
                session_id,
            )
            return

        for message_id in (
            setup.welcome_message_id,
            setup.intention_message_id,
            setup.nudge_message_id,
        ):
            if message_id is None:
                continue
            await best_effort(
                channel.get_partial_message(message_id).delete(),
                logger,
                "Failed to delete setup message %s for session %s",
                message_id,
                session_id,
            )

    # ------------------------------------------------------------------
    # Startup crash cleanup
    # ------------------------------------------------------------------

    async def _cleanup_crashed_sessions(
        self, sessions: Sequence[CrashedSession]
    ) -> None:
        """Tidy the Discord messages of sessions the last process left behind.

        Called once after the first ``on_ready`` with the sessions
        ``db.reconcile_crashed_sessions`` marked crashed at startup. Message
        ids come from SQLite (sessions from before they were persisted have
        none and are skipped). Per pre-crash status:

        - ``pending`` / ``intention_set`` — the welcome gets
          :data:`SESSION_RECORD_INTERRUPTED` as content and its duration
          buttons disabled (same shape as pending expiry).
        - ``active`` — the frozen timer becomes a plain-text record whose
          range line reads :data:`SESSION_RECORD_INTERRUPTED`.
        - ``followup`` — the timer had finished; it is (re)written to the
          normal session record in case the crash hit before end-of-session
          finalized it.

        Voice status is left alone: Ocha isn't connected after a restart and
        lacks Manage Channels, so Discord would refuse it. Every edit is
        best-effort and edits are paced by
        :data:`CRASH_CLEANUP_INTERVAL_SECONDS`.
        """
        edits_done = 0
        for crashed in sessions:
            try:
                channel_id = int(crashed.text_channel_id)
            except ValueError:
                logger.warning(
                    "Crashed session %s has a non-numeric channel id %r — skipping",
                    crashed.session_id,
                    crashed.text_channel_id,
                )
                continue
            channel = self.client.get_channel(channel_id)
            if not isinstance(channel, (discord.VoiceChannel, discord.TextChannel)):
                logger.warning(
                    "Channel %s for crashed session %s is not a voice or text"
                    " channel — skipping cleanup",
                    crashed.text_channel_id,
                    crashed.session_id,
                )
                continue

            interrupted_at = datetime.fromisoformat(crashed.ended_at)
            status = crashed.previous_status
            if status in ("pending", "intention_set"):
                if crashed.welcome_message_id is None:
                    continue
                message_id = crashed.welcome_message_id
                call = channel.get_partial_message(message_id).edit(
                    content=SESSION_RECORD_INTERRUPTED.format(
                        hhmm=timer_format.format_hhmm(interrupted_at, TEAMODE_TIMEZONE)
                    ),
                    embed=_build_welcome_embed(),
                    view=_build_timer_view(crashed.session_id, disabled=True),
                )
            elif (
                status in ("active", "followup")
                and crashed.timer_message_id is not None
                and crashed.duration_minutes is not None
                and crashed.started_at is not None
            ):
                message_id = crashed.timer_message_id
                if status == "active":
                    content = _build_interrupted_record_content(
                        intention=crashed.intention,
                        duration_minutes=crashed.duration_minutes,
                        facilitator_id=crashed.facilitator_id,
                        interrupted_at=interrupted_at,
                    )
                else:
                    content = _build_session_record_content(
                        intention=crashed.intention,
                        duration_minutes=crashed.duration_minutes,
                        facilitator_id=crashed.facilitator_id,
                        started_at=datetime.fromisoformat(crashed.started_at),
                    )
                call = channel.get_partial_message(message_id).edit(
                    content=content,
                    embed=None,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                continue

            if edits_done:
                await asyncio.sleep(CRASH_CLEANUP_INTERVAL_SECONDS)
            edits_done += 1
            if await best_effort(
                call,
                logger,
                "Failed to clean up message %s for crashed session %s",
                message_id,
                crashed.session_id,
            ):
                logger.info(
                    "Cleaned up %s message for crashed session %s",
                    status,
                    crashed.session_id,
                )

    # ------------------------------------------------------------------
    # Pending-session expiry
    # ------------------------------------------------------------------

    def _arm_pending_expiry(self, session_id: int) -> None:
        """Spawn the pending-expiry watchdog for a freshly created session."""
        task = spawn_logged(
            self._run_pending_expiry(session_id=session_id),
            name=f"pending-expiry:{session_id}",
        )
        self._rt.session(session_id).pending_expiry_task = task

    async def _run_pending_expiry(
        self,
        *,
        session_id: int,
        sleep_seconds: float = PENDING_TIMEOUT_SECONDS,
    ) -> None:
        """Cancel *session_id* if it is still PENDING after *sleep_seconds*.

        Cancelled (via ``SessionRuntime.pending_expiry_task``) once
        the intention is submitted — see ``IntentionModal.on_submit``. This
        is the one terminal path that edits the welcome message rather than
        deleting it (deletion is for the messages of a session that
        actually ran).
        """
        try:
            await asyncio.sleep(sleep_seconds)
        except asyncio.CancelledError:
            return

        session = self._registry.get(session_id)
        if session is None or session.state != SessionState.PENDING:
            # Already advanced or cleaned up — nothing to expire.
            return

        self._registry.mark_cancelled(session_id=session_id)
        self._reset_streak(int(session.text_channel_id))

        runtime = self._rt.peek_session(session_id)
        setup = runtime.setup if runtime is not None else None
        if setup is not None:
            channel = self.client.get_channel(setup.channel_id)
            if isinstance(channel, (discord.VoiceChannel, discord.TextChannel)):
                await best_effort(
                    channel.get_partial_message(setup.welcome_message_id).edit(
                        content=MSG_PENDING_EXPIRED,
                        embed=_build_welcome_embed(),
                        view=_build_timer_view(session_id, disabled=True),
                    ),
                    logger,
                    "Failed to edit welcome message on pending expiry for session %s",
                    session_id,
                )
            else:
                logger.warning(
                    "Channel %s for session %s is not a voice or text channel —"
                    " skipping pending-expiry edit",
                    setup.channel_id,
                    session_id,
                )

        logger.info(
            "Pending session %s expired after %ss with no duration picked",
            session_id,
            sleep_seconds,
        )
        await self._on_session_terminal(
            session_id,
            delete_setup_messages=False,
        )

    async def _run_end_of_session(
        self,
        *,
        session_id: int,
        voice_client: discord.VoiceClient | None,
        channel: discord.abc.Messageable | None,
    ) -> None:
        """Run the full end-of-session sequence after countdown reaches zero.

        Order: finalize the timer message to a plain-text record →
        Session-complete embed (@-mention) → reverie+disconnect → Reflect
        embed (facilitator prompt) → pre-populate reactions → 3-minute
        watchdog.

        A Groove session (*voice_client* ``None``) skips the voice status,
        plays the reverie on the host machine instead, and follows it with
        a ``GROOVE_END_PING`` @-mention of the facilitator.
        """
        await self._finalize_timer_record(session_id)

        if channel is None:
            logger.warning(
                "No channel reference for session %s end-of-session sequence",
                session_id,
            )
            return

        # In-memory cleanup ids are keyed by the text channel, when it has one.
        channel_id: int | None = getattr(channel, "id", None)
        session = self._registry.get(session_id)

        await self._post_times_up(
            session_id, session, voice_client, channel, channel_id
        )
        await self._play_end_chime(
            session_id, session, voice_client, channel, channel_id
        )
        await self._post_reflect(session_id, channel, channel_id)
        self._rt.session(session_id).watchdog_task = spawn_logged(
            self._run_followup_watchdog(session_id),
            name=f"followup-watchdog:{session_id}",
        )

    async def _finalize_timer_record(self, session_id: int) -> None:
        """Rewrite the timer message to a compact plain-text session record.

        Strips its embed and rewrites the content (intention, duration +
        facilitator, range), so what persists in the channel long-term
        isn't a lingering fielded embed. Best-effort: a failure here must
        not block the rest of end-of-session. The edit state or session can
        be missing under unusual orderings (e.g. cleaned up concurrently) —
        finalization is skipped then rather than raising.
        """
        runtime = self._rt.peek_session(session_id)
        edit_state = runtime.edit_state if runtime is not None else None
        if runtime is not None:
            runtime.edit_state = None
        session = self._registry.get(session_id)
        if edit_state is None or session is None:
            return
        assert session.duration_minutes is not None
        record_content = _build_session_record_content(
            intention=session.intention,
            duration_minutes=session.duration_minutes,
            facilitator_id=session.handoff_facilitator_id or session.facilitator_id,
            started_at=edit_state.started_at,
        )
        try:
            await edit_state.message.edit(
                content=record_content,
                embed=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning(
                "Failed to finalize timer message to session record for session %s",
                session_id,
            )

    async def _post_times_up(
        self,
        session_id: int,
        session: Session | None,
        voice_client: discord.VoiceClient | None,
        channel: discord.abc.Messageable,
        channel_id: int | None,
    ) -> None:
        """Post Time's up (@-mentioning the voice members), then set the
        Finished voice status, and remember the message for cleanup."""
        voice_channel = voice_client.channel if voice_client is not None else None
        if isinstance(voice_channel, discord.VoiceChannel):
            bot_id = self.client.user.id if self.client.user else None
            members = [m for m in voice_channel.members if not m.bot and m.id != bot_id]
        else:
            members = []

        if members:
            mentions = " ".join(m.mention for m in members)
            mention_content = END_OF_SESSION_MENTION.format(mentions=mentions)
        else:
            mention_content = END_OF_SESSION_NO_MENTION

        session_complete_embed = discord.Embed(
            title=END_EMBED_TITLE,
            description=f"### {END_EMBED_BODY}",
            color=COLORS["end_of_session"],
        )
        end_message = await channel.send(
            content=mention_content, embed=session_complete_embed
        )

        # Set the Finished voice status now that Time's up has posted.
        if session is not None and session.mode == SessionMode.VOICE:
            await self._set_voice_status(
                int(session.voice_channel_id),
                VOICE_STATUS_FINISHED.format(
                    hhmm=timer_format.format_hhmm(_now(), TEAMODE_TIMEZONE)
                ),
            )

        # Remember this "Time's up" message so the *next* /teamode invoked
        # in the same text channel can delete it (see CommandsMixin —
        # in-memory only, lost on restart, which is accepted).
        if channel_id is not None:
            self._rt.channel(channel_id).cleanup.times_up_id = end_message.id

    async def _play_end_chime(
        self,
        session_id: int,
        session: Session | None,
        voice_client: discord.VoiceClient | None,
        channel: discord.abc.Messageable,
        channel_id: int | None,
    ) -> None:
        """Play the reverie and disconnect (voice), or play it on the host
        machine and ping the facilitator (Groove)."""
        if voice_client is not None:
            playback_ok = await voice.play_reverie_then_disconnect(voice_client)
        else:
            playback_ok = await local_audio.play(voice.REVERIE_PATH)
        if not playback_ok:
            logger.warning("Reverie playback failed for session %s", session_id)

        if session is None or session.mode != SessionMode.GROOVE:
            return
        # In content, not an embed, so the mention actually notifies — a
        # backup for when the host-machine chime can't be heard.
        try:
            ping_message = await channel.send(
                GROOVE_END_PING.format(mention=f"<@{session.facilitator_id}>"),
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        except discord.HTTPException:
            logger.warning("Failed to send Groove ping for session %s", session_id)
            return
        if channel_id is not None:
            self._rt.channel(channel_id).cleanup.ping_id = ping_message.id

    async def _post_reflect(
        self,
        session_id: int,
        channel: discord.abc.Messageable,
        channel_id: int | None,
    ) -> None:
        """Post the Reflect prompt with its ✅/⛔ reactions, and remember it
        for the reaction listener and the next session's cleanup (which
        strips its embed)."""
        reflect_embed = discord.Embed(
            title=REFLECT_EMBED_TITLE,
            description=REFLECT_EMBED_DESCRIPTION,
            color=COLORS["end_of_session"],
        )
        reflect_msg = await channel.send(content=FOLLOWUP_PROMPT, embed=reflect_embed)
        await reflect_msg.add_reaction("✅")
        await reflect_msg.add_reaction("⛔")

        self._rt.session(session_id).reflect_message_id = reflect_msg.id
        if channel_id is not None:
            self._rt.channel(channel_id).cleanup.reflect_id = reflect_msg.id

    async def _run_followup_watchdog(self, session_id: int) -> None:
        """Mark *session_id* followup_timeout if no facilitator ✅/⛔ arrives
        within ``FOLLOWUP_TIMEOUT_SECONDS``.

        Cancelled by the facilitator's reaction (via the terminal cleanup).
        """
        try:
            await asyncio.sleep(FOLLOWUP_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            return
        timed_out_session = self._registry.get(session_id)
        try:
            self._registry.mark_followup_timeout(session_id=session_id)
        except Exception:  # broad on purpose: the cleanup below must still run
            logger.exception("mark_followup_timeout failed for session %s", session_id)
        if timed_out_session is not None:
            self._reset_streak(int(timed_out_session.text_channel_id))
        logger.info(
            "Follow-up watchdog fired for session %s — marked followup_timeout",
            session_id,
        )
        await self._on_session_terminal(session_id)

    async def on_raw_reaction_add(
        self, payload: discord.RawReactionActionEvent
    ) -> None:
        """Facilitator-authoritative reaction handler for the Reflect message.

        The facilitator's ✅ or ⛔ reaction on the Reflect embed sets
        ``completed_intention`` and terminates the watchdog. Non-facilitator
        reactions and the bot's own pre-populated reactions are ignored.
        """
        # Ignore the bot's own pre-populated reactions.
        if self.client.user is not None and payload.user_id == self.client.user.id:
            return

        # Find the session whose Reflect message matches this payload.
        session_id = self._rt.session_for_reflect(payload.message_id)
        if session_id is None:
            return

        # Look up the session; it must be in followup state.
        session = self._registry.get(session_id)
        if session is None:
            return

        if session.state != SessionState.FOLLOWUP:
            return

        emoji_str = str(payload.emoji)
        if emoji_str not in ("✅", "⛔"):
            return

        # Non-facilitator reaction: log only.
        if payload.user_id != int(session.facilitator_id):
            logger.info(
                "Non-facilitator reaction %s by user %s on session %s — logged only",
                emoji_str,
                payload.user_id,
                session_id,
            )
            return

        # Facilitator reaction — authoritative answer. Read before
        # _on_session_terminal drops the runtime (which also cancels the
        # watchdog and forgets the Reflect id, so a second reaction is
        # ignored).
        runtime = self._rt.peek_session(session_id)
        chained = runtime is not None and runtime.chained_via_go_again

        if emoji_str == "✅":
            self._registry.mark_completed(
                session_id=session_id,
                completed_intention=1,
                followup_note=None,
            )
            await self._on_session_terminal(session_id)
            await self._post_chain_prompt(
                session_id, session.text_channel_id, chained=chained
            )
        else:
            # ⛔ — record incomplete, then post the "why" prompt.
            self._registry.mark_completed(
                session_id=session_id,
                completed_intention=0,
                followup_note=None,
            )
            await self._on_session_terminal(session_id)
            channel = self.client.get_channel(int(session.text_channel_id))
            if isinstance(channel, discord.abc.Messageable):
                why_message = await channel.send(
                    FOLLOWUP_WHY_PROMPT.format(facilitator_id=session.facilitator_id)
                )
                text_channel_id = getattr(channel, "id", None)
                if text_channel_id is not None:
                    self._rt.channel(text_channel_id).cleanup.why_id = why_message.id
            elif channel is not None:
                logger.warning(
                    "Channel %s for session %s is not sendable —"
                    " skipping follow-up why prompt",
                    session.text_channel_id,
                    session_id,
                )
            # Chain prompt follows the "why" line, per every path above.
            await self._post_chain_prompt(
                session_id, session.text_channel_id, chained=chained
            )

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Automatic facilitator handoff and solo-grace watchdog for voice events.

        Fires whenever any guild member's voice state changes.

        Join path: if the facilitator rejoins a channel with an active
        session and a solo-grace watchdog is pending, cancel the watchdog.

        Leave path: if the facilitator leaves a channel with an active session
        and no other humans remain, arm the 5-minute solo-grace watchdog. If
        other humans remain, pick a new facilitator at random (auto-handoff).
        """
        moved = (
            before.channel is None
            or after.channel is None
            or before.channel.id != after.channel.id
        )
        if not moved:
            return  # Same channel (mute, deafen, ...) — neither join nor leave.
        if after.channel is not None:
            self._on_voice_join(member, after.channel.id)
        if before.channel is not None:
            await self._on_voice_leave(member, before.channel)

    def _on_voice_join(self, member: discord.Member, channel_id: int) -> None:
        """Record a late joiner, and cancel the solo-grace watchdog when the
        facilitator rejoins within the grace window."""
        session = self._registry.find_active_in_voice_channel(str(channel_id))
        if session is None:
            return

        bot_id = self.client.user.id if self.client.user else None
        if (
            session.state is SessionState.ACTIVE
            and not member.bot
            and member.id != bot_id
        ):
            # Late joiner — bookkeeping only, never breaks the flow.
            try:
                self._registry.record_participants(
                    session_id=session.session_id,
                    user_ids=[str(member.id)],
                    joined_late=True,
                )
            except sqlite3.Error:
                logger.exception(
                    "Failed to record late joiner for session %s", session.session_id
                )
            self._focus.participant_joined(session.session_id, str(member.id))

        runtime = self._rt.peek_session(session.session_id)
        if (
            runtime is not None
            and runtime.solo_grace_task is not None
            and str(member.id) == session.facilitator_id
        ):
            # No need to await — the watchdog's CancelledError handler exits.
            runtime.solo_grace_task.cancel()
            runtime.solo_grace_task = None

    async def _on_voice_leave(
        self, member: discord.Member, left: VoiceMembersChannel
    ) -> None:
        """When the facilitator leaves *left* mid-session, arm solo grace
        (nobody left) or hand the session to someone still there."""
        session = self._registry.find_active_in_voice_channel(str(left.id))
        if session is None or str(member.id) != session.facilitator_id:
            return

        # Remaining human members (excluding the leaver and the bot).
        bot_id = self.client.user.id if self.client.user else None
        remaining = [
            m
            for m in left.members
            if not m.bot and m.id != member.id and m.id != bot_id
        ]
        if remaining:
            await self._auto_handoff(session, random.choice(remaining))
            return

        # Solo leave — arm the 5-minute rejoin watchdog, unless one is
        # already pending.
        runtime = self._rt.session(session.session_id)
        if runtime.solo_grace_task is None:
            runtime.solo_grace_task = spawn_logged(
                self._run_solo_grace(session_id=session.session_id),
                name=f"solo-grace:{session.session_id}",
            )

    async def _auto_handoff(
        self, session: Session, new_facilitator: discord.Member
    ) -> None:
        """Record *new_facilitator* as the session's facilitator and announce it."""
        old_facilitator_id = session.facilitator_id  # before mark_handoff
        self._registry.mark_handoff(
            session_id=session.session_id,
            handoff_facilitator_id=str(new_facilitator.id),
        )
        self._focus.facilitator_changed(
            session.session_id, new_facilitator.display_name
        )

        channel = self.client.get_channel(int(session.text_channel_id))
        if isinstance(channel, discord.abc.Messageable):
            content = AUTO_HANDOFF_ANNOUNCE.format(
                old_facilitator_id=old_facilitator_id,
                new_facilitator_id=new_facilitator.id,
            )
            try:
                await channel.send(content)
            except discord.HTTPException:
                logger.exception(
                    "Failed to announce auto handoff for session %s",
                    session.session_id,
                )
        elif channel is not None:
            logger.warning(
                "Channel %s for session %s is not sendable — "
                "skipping auto-handoff announcement",
                session.text_channel_id,
                session.session_id,
            )

    async def _run_solo_grace(
        self,
        *,
        session_id: int,
        sleep_seconds: float = SOLO_GRACE_SECONDS,
    ) -> None:
        """5-minute rejoin watchdog for solo facilitator-leave.

        Sleeps ``sleep_seconds``. If cancelled (facilitator rejoined), exits
        cleanly. If the sleep completes, terminates the session as
        ``cancelled``: rewrites the timer message, cancels the countdown task,
        disconnects voice, and writes status='cancelled' to SQLite.

        ``sleep_seconds`` defaults to ``SOLO_GRACE_SECONDS``. Tests pass a
        small value (e.g. 0 or 0.01) to exercise the timeout path without
        waiting 5 minutes.
        """
        try:
            await asyncio.sleep(sleep_seconds)
        except asyncio.CancelledError:
            # Facilitator rejoined within the grace window — nothing to do.
            return

        # Timeout fired. Take the resources off the runtime (it may be gone
        # already) so no tick edits the timer message after this point.
        timed_out_session = self._registry.get(session_id)
        countdown_task = voice_client = edit_state = None
        runtime = self._rt.peek_session(session_id)
        if runtime is not None:
            countdown_task, runtime.countdown_task = runtime.countdown_task, None
            voice_client, runtime.voice_client = runtime.voice_client, None
            edit_state, runtime.edit_state = runtime.edit_state, None
            runtime.solo_grace_task = None

        # 1) Cancel the countdown task so it doesn't trigger end-of-session.
        if countdown_task is not None:
            countdown_task.cancel()
            try:
                await countdown_task
            except (asyncio.CancelledError, Exception):
                # Best-effort: a swallowed exception here is acceptable —
                # we're tearing the session down anyway.
                pass

        # 2) Rewrite the timer message: freeze the last embed but recolor it
        # muted red (COLORS["crashed"]) so it no longer looks live, and swap
        # the content to the solo-grace-ended message — no further edits
        # follow (the edit state was taken above).
        if edit_state is not None:
            frozen_embed: discord.Embed | None = None
            if edit_state.message.embeds:
                frozen_embed = edit_state.message.embeds[0].copy()
                frozen_embed.color = COLORS["crashed"]
            try:
                await edit_state.message.edit(
                    content=SOLO_GRACE_ENDED, embed=frozen_embed
                )
            except discord.HTTPException:
                logger.exception(
                    "Failed to edit timer message on solo-grace timeout for session %s",
                    session_id,
                )

        # 3) Set the Cancelled voice status while still connected — Discord
        # requires Manage Channels to set it after disconnecting.
        if voice_client is not None and isinstance(
            voice_client.channel, discord.VoiceChannel
        ):
            await self._set_voice_status(voice_client.channel, VOICE_STATUS_CANCELLED)

        # 4) Disconnect voice (no reverie).
        if voice_client is not None:
            try:
                await voice.disconnect(voice_client)
            except Exception:  # broad on purpose: steps 5-6 must still run
                logger.exception(
                    "Failed to disconnect voice on solo-grace timeout for session %s",
                    session_id,
                )

        # 5) Write status='cancelled' to SQLite.
        try:
            self._registry.mark_cancelled(session_id=session_id)
        except Exception:  # broad on purpose: step 6 and terminal cleanup must run
            logger.exception(
                "Failed to mark session %s cancelled on solo-grace timeout",
                session_id,
            )

        # 6) Reset the channel's streak — a cancelled session breaks the chain.
        if timed_out_session is not None:
            self._reset_streak(int(timed_out_session.text_channel_id))

        await self._on_session_terminal(session_id)
