"""Countdown tick handling: edit cadence, wrap-up nudge, and 429 backoff."""

from __future__ import annotations

import asyncio
import logging

import discord

from app import local_audio, timer_format, voice
from app.constants import (
    BACKOFF_FLOOR_CAP,
    BACKOFF_FLOOR_DEFAULT,
    EDIT_INTERVAL_SECONDS,
    TICK_TIMEOUT_SECONDS,
    WRAP_UP_MINUTES,
)
from app.discord_bot.tasks import spawn_logged
from app.discord_bot.runtime import RuntimeStore, SessionRuntime
from app.discord_bot.views import _build_timer_message, _EditState
from app.session import Session, SessionMode, SessionRegistry, SessionState

logger = logging.getLogger(__name__)


class TimerMixin:
    """Countdown tick callback, mixed into :class:`TeaModeBot`."""

    # Attributes provided by TeaModeBot.__init__ — declared here so pyright
    # can type-check the mixin's own methods in isolation.
    _registry: SessionRegistry
    _rt: RuntimeStore

    async def _on_countdown_tick(self, session_id: int, seconds_remaining: int) -> None:
        """Tick callback injected into ``run_countdown``.

        ``run_countdown`` awaits each tick inline, so a tick that raises or
        hangs would end or freeze the countdown and leave the session stuck
        ACTIVE. This wrapper bounds a tick to *TICK_TIMEOUT_SECONDS* and
        logs any failure instead of propagating it; cancellation still
        propagates (``CancelledError`` is not an ``Exception``).
        """
        try:
            async with asyncio.timeout(TICK_TIMEOUT_SECONDS):
                await self._run_countdown_tick(session_id, seconds_remaining)
        except TimeoutError:
            logger.warning(
                "Countdown tick for session %s at %ds timed out after %.0fs",
                session_id,
                seconds_remaining,
                TICK_TIMEOUT_SECONDS,
            )
        except Exception:  # broad on purpose: a tick must never end the countdown
            logger.exception(
                "Countdown tick for session %s at %ds failed",
                session_id,
                seconds_remaining,
            )

    async def _run_countdown_tick(
        self, session_id: int, seconds_remaining: int
    ) -> None:
        """One countdown tick: wrap-up nudge, then the timer edit.

        Fires every second.  Checks the one-time wrap-up nudge first (it has
        its own trigger point, independent of the edit cadence), then only
        attempts a Discord message edit on ticks that are multiples of
        *EDIT_INTERVAL_SECONDS* or on the final tick (``seconds_remaining ==
        0``).

        Skips the edit if the per-session lock is already held (a previous
        edit is still in flight).  Applies exponential backoff on HTTP 429.
        """
        runtime = self._rt.peek_session(session_id)
        edit_state = runtime.edit_state if runtime is not None else None
        if runtime is None or edit_state is None:
            # Session was cleaned up; nothing to do.
            return

        # Check the session for the message content.
        session = self._registry.get(session_id)
        if session is None:
            return

        # Wrap-up nudge: fires once, exactly at the trigger point, for
        # sessions long enough to warrant it. Checked before the edit-cadence
        # early return below since the trigger (WRAP_UP_MINUTES * 60) need
        # not fall on an EDIT_INTERVAL_SECONDS boundary in general (it does
        # today, but this keeps the two concerns independent).
        if (
            not edit_state.nudge_sent
            and session.duration_minutes is not None
            and timer_format.should_nudge(session.duration_minutes, seconds_remaining)
        ):
            await self._send_wrap_up_nudge(session_id, runtime, edit_state)

        if self._should_skip_edit(session_id, edit_state, seconds_remaining):
            return
        await self._edit_timer_message(
            session_id, session, edit_state, seconds_remaining
        )

    async def _send_wrap_up_nudge(
        self, session_id: int, runtime: SessionRuntime, edit_state: _EditState
    ) -> None:
        """Post the wrap-up nudge and play the wind chime, once, if the
        session is still ACTIVE."""
        # Re-check liveness at fire time — never nudge a session that
        # has since left ACTIVE (e.g. cancelled via solo grace).
        live_session = self._registry.get(session_id)
        if live_session is None or live_session.state != SessionState.ACTIVE:
            return
        edit_state.nudge_sent = True
        channel = getattr(edit_state.message, "channel", None)
        if channel is not None:
            try:
                nudge_message = await channel.send(
                    timer_format.format_wrap_up_nudge(WRAP_UP_MINUTES)
                )
            except discord.HTTPException:
                logger.warning(
                    "Failed to send wrap-up nudge for session %s", session_id
                )
            else:
                if runtime.setup is not None:
                    runtime.setup.nudge_message_id = nudge_message.id

        # The chime fires only when the nudge fires (above), whether
        # or not the nudge message send itself succeeded. A Groove
        # session plays it on the host machine, in the background so
        # the tick isn't held up for the chime's length.
        voice_client = runtime.voice_client
        if live_session.mode == SessionMode.GROOVE:

            async def _local_chime() -> None:
                await local_audio.play(voice.WIND_CHIME_PATH)

            spawn_logged(_local_chime(), name=f"groove-wind-chime:{session_id}")
        elif voice_client is None:
            logger.warning(
                "No voice client for session %s — skipping wind chime",
                session_id,
            )
        else:
            voice.play_wind_chime(voice_client)

    def _should_skip_edit(
        self, session_id: int, edit_state: _EditState, seconds_remaining: int
    ) -> bool:
        """Whether this tick must not edit the timer message: off the edit
        cadence, inside the 429 backoff floor, or an edit still in flight."""
        # Only edit on 10-second boundaries and at zero.
        if seconds_remaining % EDIT_INTERVAL_SECONDS != 0 and seconds_remaining != 0:
            return True

        # 429 backoff gate: skip edits until backoff_floor seconds have
        # elapsed since the last 429. seconds_remaining counts down ~1 per
        # real second (see run_countdown's drift correction), so the
        # difference doubles as elapsed real time without a separate clock
        # — keeps this deterministic under tests. The final tick (0) is not
        # special-cased, so it can still be skipped while inside the floor.
        if edit_state.last_429_seconds_remaining is not None:
            elapsed = edit_state.last_429_seconds_remaining - seconds_remaining
            if elapsed < edit_state.backoff_floor:
                logger.debug(
                    "Skipping edit for session %s at %ds — within 429 backoff floor",
                    session_id,
                    seconds_remaining,
                )
                return True

        # Skip if a previous edit is still in flight. run_countdown awaits
        # on_tick inline (no concurrent ticks in production), so this never
        # actually trips today — kept as a defensive no-op for a future
        # caller that might invoke ticks concurrently.
        if edit_state.lock.locked():
            logger.debug(
                "Skipping edit for session %s at %ds — previous edit in flight",
                session_id,
                seconds_remaining,
            )
            return True

        return False

    async def _edit_timer_message(
        self,
        session_id: int,
        session: Session,
        edit_state: _EditState,
        seconds_remaining: int,
    ) -> None:
        """Edit the timer message to *seconds_remaining*, adjusting the 429
        backoff floor on the outcome."""
        async with edit_state.lock:
            # duration_minutes is always set by this point — the session
            # reached ACTIVE via mark_active, which requires it.
            assert session.duration_minutes is not None
            content, embed = _build_timer_message(
                intention=session.intention,
                duration_minutes=session.duration_minutes,
                facilitator_id=session.handoff_facilitator_id or session.facilitator_id,
                started_at=edit_state.started_at,
                seconds_remaining=seconds_remaining,
                mention_line=edit_state.mention_line,
            )
            try:
                # AllowedMentions.none() is explicit belt-and-suspenders —
                # Discord does not re-ping on message edits regardless —
                # while the mention line itself stays in the edited content
                # so it remains visible for the rest of the session.
                await edit_state.message.edit(
                    content=content,
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                # Successful edit — decay backoff floor back to default and
                # clear the gate.
                edit_state.backoff_floor = BACKOFF_FLOOR_DEFAULT
                edit_state.last_429_seconds_remaining = None
            except discord.HTTPException as exc:
                if exc.status == 429:
                    # Rate limited — double the floor, respect the cap, and
                    # arm the gate from this point.
                    edit_state.backoff_floor = min(
                        edit_state.backoff_floor * 2, BACKOFF_FLOOR_CAP
                    )
                    edit_state.last_429_seconds_remaining = seconds_remaining
                    logger.warning(
                        "Rate limited on session %s timer edit; backoff floor now %.0fs",
                        session_id,
                        edit_state.backoff_floor,
                    )
                else:
                    logger.warning(
                        "HTTP %s editing timer message for session %s",
                        exc.status,
                        session_id,
                    )
