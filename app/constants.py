"""Central home for every tunable number, palette value, and Discord-facing
string in TeaMode.

Anything Ocha sends to Discord (message content, embed titles/descriptions,
button labels, modal titles/labels, slash-command descriptions, voice
channel statuses) and every tunable number (durations, timeouts, limits,
intervals, widths) lives here as a named constant. Variable parts use
``str.format`` placeholders (e.g. ``{seconds}``) — callers do
``CONSTANT.format(seconds=...)``.

This module must not import ``discord`` or ``app.config`` (or anything from
``app.discord_bot``) — it is pure data so it can be read and tested in
isolation.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------
#
# For manual smoke tests in Discord, temporarily lower these (and revert
# before committing):
#   PENDING_TIMEOUT_SECONDS 600 -> 30    pending-expiry without waiting 10 min
#   WRAP_UP_MINUTES 3 -> 1, NUDGE_MIN_DURATION_MINUTES 10 -> 2
#                                        wrap-up nudge on a 2-min Custom session
#   BREAK_MINUTES 5 -> 1, LONG_BREAK_MINUTES 10 -> 2
#   LONG_BREAK_MIN_SESSION_MINUTES 25 -> 1
#                                        long break after 1-min chained sessions
#   GO_AGAIN_TIMEOUT_SECONDS 180 -> 30   chain prompt expiry
#   FOLLOWUP_TIMEOUT_SECONDS 180 -> 30   ✅/⛔ follow-up timeout
#   SOLO_GRACE_SECONDS 300 -> 30         facilitator-left grace period
# Short sessions need no edit: use the Custom button (1 minute minimum).

DURATIONS_MINUTES: tuple[int, ...] = (5, 10, 25, 50)  # preset timer buttons
# Bounds for the "Custom" timer button's minutes field (inclusive).
CUSTOM_MIN_MINUTES = 1
CUSTOM_MAX_MINUTES = 180

RATE_LIMIT_WINDOW_SECONDS = 300
RATE_LIMIT_ALLOWANCE = 3
GUILD_DAILY_CAP = 50
WRAP_UP_MINUTES = 3
NUDGE_MIN_DURATION_MINUTES = 10
PENDING_TIMEOUT_SECONDS = 600
BREAK_MINUTES = 5
LONG_BREAK_MINUTES = 10
LONG_BREAK_MIN_SESSION_MINUTES = 25  # sessions this long count toward the streak
LONG_BREAK_STREAK = 2  # chained qualifying sessions before the long break
GO_AGAIN_TIMEOUT_SECONDS = 180
CLEAR_SCAN_LIMIT = 800
# Pause between /clear deletes — stays under Discord's ~5 deletes per 5 s
# per channel.
CLEAR_DELETE_INTERVAL_SECONDS = 1.0

FOLLOWUP_TIMEOUT_SECONDS = 180
CRASH_CLEANUP_INTERVAL_SECONDS = 1.0  # pause between startup cleanup edits
SOLO_GRACE_SECONDS = 300
EDIT_INTERVAL_SECONDS = 10  # timer embed edit cadence
BACKOFF_FLOOR_DEFAULT = 10.0  # timer-edit backoff floor (s); doubles per 429
BACKOFF_FLOOR_CAP = 60.0  # upper bound for that doubling
# Upper bound on one countdown tick (timer edit + wrap-up nudge). A tick
# that hangs past this is abandoned so the countdown keeps going.
TICK_TIMEOUT_SECONDS = 20.0
# An ACTIVE session this far past its scheduled end is treated as stuck
# and ended when a new session is started in its channel.
STALE_SESSION_GRACE_SECONDS = 120

WELCOME_PROMPT_DELAY_SECONDS = 1.0  # welcome -> Set Intention prompt gap
INTENTION_MAX_LENGTH = 4000  # Discord modal text-input limit

PROGRESS_BAR_WIDTH = 10
TIMER_FIELD_VALUE_MAX_LENGTH = 1024  # Discord embed field.value hard limit
STATS_WINDOWS_DAYS: tuple[int, ...] = (7, 30)
PID_FILE_PATH = "/tmp/teamode.pid"
DEFAULT_TIMEZONE = "America/Los_Angeles"

# ---------------------------------------------------------------------------
# Palette — UI-ADR § "Color palette"
# ---------------------------------------------------------------------------

COLOR_MATCHA_SAGE = "#7B9D6F"
COLOR_STEEPING_FOREST = "#3F5E4A"
COLOR_MUTED_GREY = "#8A8A8A"
COLOR_MUTED_RED = "#A05A5A"
COLOR_OOLONG_AMBER = "#C97B53"

# ---------------------------------------------------------------------------
# Existing copy — /teamode invocation guard (commands.py)
# ---------------------------------------------------------------------------

MSG_WRONG_CHANNEL = "Run `/teamode` from a voice channel's text chat."
MSG_NOT_IN_VOICE = "Join the voice channel first, then try again."
MSG_SESSION_ACTIVE = (
    "A TeaMode session is already running in this channel"
    " — please pick another text channel."
)

# Set-Intention participant prompt. ``{mentions}`` is "" when the voice
# channel has no non-bot members, or "<mention> <mention> " (note the
# trailing space) when it does — one template reproduces both call-site
# outputs byte-for-byte.
MSG_PARTICIPANT_PROMPT = (
    "🥅 **[Set Intention]** {mentions}Please share your intention "
    "for this session in voice or type it in the chat."
)

TEAMODE_COMMAND_DESCRIPTION = "Start a TeaMode focus session in this voice channel."
HANDOFF_COMMAND_DESCRIPTION = (
    "Transfer the facilitator role to another voice-channel member."
)
HANDOFF_MEMBER_DESCRIPTION = "The voice-channel member to make the new facilitator."

# /groove — a session run from any text channel, with chimes played on the
# host machine instead of in voice (see app.local_audio).
GROOVE_COMMAND_DESCRIPTION = (
    "Start a TeaMode session from a text channel,"
    " with chimes played on the host machine."
)
MSG_GROOVE_NO_HANDOFF = "Handoff isn't available in Groove sessions."
# Sent after the reverie at the end of a Groove session. ``{mention}`` is the
# facilitator's mention — in content (not an embed) so it notifies.
GROOVE_END_PING = "{mention} 🔔 Time's up."

# /handoff guard refusals
MSG_HANDOFF_NO_SESSION = "No active TeaMode session in this channel."
MSG_HANDOFF_NOT_FACILITATOR = "Only the facilitator can hand off the role."
MSG_HANDOFF_SELF = "You are already the facilitator."
MSG_HANDOFF_TARGET_BOT = "Pick a human voice-channel member."
MSG_HANDOFF_TARGET_NOT_IN_VOICE = "Target must be in the voice channel."

# Manual /handoff, and automatic (facilitator-left-voice) handoff announcements.
HANDOFF_ANNOUNCE = (
    "<@{old_facilitator_id}> handed off — <@{new_facilitator_id}>,"
    " you're now the facilitator."
)
AUTO_HANDOFF_ANNOUNCE = (
    "<@{old_facilitator_id}> left — <@{new_facilitator_id}>,"
    " you're now the facilitator."
)

# ---------------------------------------------------------------------------
# Existing copy — welcome embed and timer-pick view (views.py)
# ---------------------------------------------------------------------------

WELCOME_EMBED_TITLE = "🍵 Now Entering TeaMode"
WELCOME_EMBED_DESCRIPTION = (
    "### Time for TeaMode!\n"
    "### · Grab your tea (or water/beverage of your choice),\n"
    "### · Clear your desk,\n"
    "### · And silence all distractions (like phones, impromptu meetings).\n\n"
    "### ⏳ **How long would you like to focus today?**"
)
TIMER_BUTTON_LABEL = "{minutes} min"
TIMER_CUSTOM_LABEL = "Custom"
TIMER_UNTIL_LABEL = "Until…"

# ---------------------------------------------------------------------------
# Existing copy — intention modal and active timer message (views.py)
# ---------------------------------------------------------------------------

INTENTION_MODAL_TITLE = "Set your intention"
INTENTION_FIELD_LABEL = "What will you focus on?"
CUSTOM_MINUTES_LABEL = "How many minutes?"
CUSTOM_MINUTES_PLACEHOLDER = "{min}–{max}"
MSG_CUSTOM_MINUTES_INVALID = (
    "Enter a whole number of minutes from {min} to {max}, then click Custom again."
)
UNTIL_TIME_LABEL = "End at what time? (e.g. 16:30)"
UNTIL_TIME_PLACEHOLDER = "9:50, 1150, 13:50, 4:30pm, 5:00 PM"
MSG_UNTIL_TIME_INVALID = (
    "Enter an end time like 9:50, 1150, 13:50, 4:30pm or 5:00 PM that is"
    " {min}–{max} minutes from now, then click Until… again."
)

MSG_NOT_FACILITATOR = "Only the facilitator can answer."
MSG_VOICE_CONNECT_FAILED = "Could not join voice — session cancelled."

# Ephemeral refusal for a stale/finished-session component interaction —
# used for every stale button (timer pick, and any added later).
MSG_SESSION_INACTIVE = "This session is no longer active."

INTENTION_LINE_UNSET = "🍵 No intention set"

# ---------------------------------------------------------------------------
# Existing copy — end-of-session sequence (lifecycle.py)
# ---------------------------------------------------------------------------

END_EMBED_TITLE = "✨ Session complete!"
END_EMBED_BODY = "🌿 Sip your tea, stretch, and notice your progress."
END_OF_SESSION_MENTION = "Time's up, {mentions}!"
END_OF_SESSION_NO_MENTION = "Time's up!"

FOLLOWUP_PROMPT = "[Follow-up] React with ✅ if you finished, or ⛔ if not."
REFLECT_EMBED_TITLE = "🌿 [Reflect]"
REFLECT_EMBED_DESCRIPTION = (
    "### Share how your session went!\n"
    "### · React with emoji\n"
    "### · Share in voice\n"
    "### · Or type in chat"
)
FOLLOWUP_WHY_PROMPT = (
    "<@{facilitator_id}> — share what got in the way: type in chat or share in voice."
)

SOLO_GRACE_ENDED = "Session ended — facilitator did not return."
STALE_SESSION_ENDED = "Session ended — the timer stopped unexpectedly."

# ---------------------------------------------------------------------------
# New copy — voice channel status (used later)
# ---------------------------------------------------------------------------

VOICE_STATUS_TIMER = "⏳ to {hhmm}"
VOICE_STATUS_FINISHED = "✨ Done at {hhmm}"
VOICE_STATUS_CANCELLED = "🍵 Cancelled"
VOICE_STATUS_BREAK = "⏸️ to {hhmm}"
VOICE_STATUS_BREAK_OVER = "✨ Break over at {hhmm}"

# ---------------------------------------------------------------------------
# New copy — timer embed (used later)
# ---------------------------------------------------------------------------

TIMER_EMBED_TITLE = "🍵 TeaMode • {duration} min session"
TIMER_FIELD_INTENTION = "Facilitator's Intention"
TIMER_FIELD_FACILITATOR = "Facilitator"
TIMER_FIELD_RANGE = "Range"
TIMER_TIME_RANGE = "{start} to {end}"
PHASE_DEEP_FOCUS = "Deep focus"
PHASE_WRAP_UP = "Wrap up — finish your current task"
TIMER_REMAINING = "⏳ {mmss} remaining"
TIMER_PROGRESS = "{bar} {percent}%"
TIMER_CONTENT = "⏳ {mmss} remaining"

# Finalized plain-text session record — replaces the fielded timer embed at
# session end, so the intention/facilitator/range history that persists in
# the channel long-term is a compact plain-text block instead of a lingering
# embed (see app.discord_bot.views._build_session_record_content).
SESSION_RECORD_INTENTION_SET = "🍵 Facilitator's Intention: {intention}"
SESSION_RECORD_INTENTION_UNSET = "🍵 No intention set"
SESSION_RECORD_META = "{duration} min session · Facilitated by <@{facilitator_id}>"
# Replaces the time-range line on a timer frozen by a bot restart, and the
# welcome content of a session that was still being set up.
SESSION_RECORD_INTERRUPTED = "⚠️ Interrupted · Ocha restarted at {hhmm}"

# ---------------------------------------------------------------------------
# New copy — chaining and breaks (used later)
# ---------------------------------------------------------------------------

CHAIN_PROMPT = "Go again? / Take a 5-minute break?"
BUTTON_GO_AGAIN = "Go again"
BUTTON_BREAK = "Take a 5-minute break"
BREAK_STARTED = "⏸️ Break started — back at {hhmm}"
BREAK_OVER = "⏸️ Break is over"
BREAK_CANCELLED = "⏸️ Break cancelled by /teamode"

# Chaining prompt after a streak of long chained sessions. ``{durations}``
# is built from STREAK_DURATION_ITEM joined by STREAK_DURATION_SEPARATOR.
CHAIN_PROMPT_STREAK = (
    "Go again? / Take a 10-minute break?"
    " You've done {count} sessions in a row ({durations})."
)
BUTTON_LONG_BREAK = "Take a 10-minute break"
STREAK_DURATION_ITEM = "{minutes} min"
STREAK_DURATION_SEPARATOR = " / "

# ---------------------------------------------------------------------------
# New copy — refusals, nudge, expiry (used later)
# ---------------------------------------------------------------------------

MSG_RATE_LIMIT_USER = "Per-user rate limit — try again in {seconds} seconds."
MSG_RATE_LIMIT_GUILD = (
    "Daily server limit reached ({cap} sessions per day) — resets at midnight."
)
# Used for WRAP_UP_MINUTES >= 2 — see MSG_WRAP_UP_NUDGE_ONE for the 1-minute case.
MSG_WRAP_UP_NUDGE = "⏰ Wrap-up nudge — {minutes} minutes left."
MSG_WRAP_UP_NUDGE_ONE = "⏰ Wrap-up nudge — 1 minute left."
MSG_PENDING_EXPIRED = "🍵 Expired"

# ---------------------------------------------------------------------------
# New copy — /stats (used later)
# ---------------------------------------------------------------------------

STATS_COMMAND_DESCRIPTION = "Show TeaMode stats for you and this server."
STATS_TITLE = "🍵 TeaMode stats"
STATS_SECTION_YOU = "You"
STATS_SECTION_SERVER = "This server"
STATS_SECTION_GROOVE = "Groove"
STATS_ROW_7D = "Last 7 days"
STATS_ROW_30D = "Last 30 days"
STATS_ROW_ALL = "All time"
# Row value per window. ``{sessions}`` is STATS_SESSIONS (or
# STATS_SESSIONS_ONE for exactly 1); STATS_ROW_VALUE_NO_RATE is used when
# there are no ✅/⛔ answers in the window (completion rate undefined).
STATS_SESSIONS = "{n} sessions"
STATS_SESSIONS_ONE = "1 session"
STATS_ROW_VALUE = "{sessions} · {minutes} min · {rate}% completed"
STATS_ROW_VALUE_NO_RATE = "{sessions} · {minutes} min · — completed"
# Streak line is shown only when the streak is >= 1 day.
STATS_STREAK = "🔥 Streak: {days} days"
STATS_STREAK_ONE = "🔥 Streak: 1 day"
STATS_EMPTY = "No sessions yet — run /teamode to start one."

# ---------------------------------------------------------------------------
# New copy — /clear (used later)
# ---------------------------------------------------------------------------

CLEAR_COMMAND_DESCRIPTION = (
    "Delete past TeaMode messages in this channel (keeps timers)."
)
CLEAR_DONE = "🧹 Cleared {n} messages."
CLEAR_NOTHING = "Nothing to clear."
CLEAR_NO_PERMISSION = "You need the Manage Messages permission to run /clear."

# ---------------------------------------------------------------------------
# New copy — welcome banner (used later)
# ---------------------------------------------------------------------------

TEACUP_BANNER = (
    "     )  )\n"
    "    (  (\n"
    "   _______\n"
    "  |       |__\n"
    "  | TEA   |  )\n"
    "  |  MODE |_/\n"
    "   \\_____/\n"
    "  '-------'"
)
# Code-block wrapper placing TEACUP_BANNER at the top of the welcome embed.
WELCOME_BANNER_BLOCK = "```\n{banner}\n```\n"

# ---------------------------------------------------------------------------
# Focus status file (TEAMODE_FOCUS_STATE_PATH) — read by focustimer-sync
# ---------------------------------------------------------------------------

# How long an ended session stays in the focus status file (with its
# ended_at and terminal status) before the next write prunes it, so a
# reader that was down when the session ended can still pick it up.
FOCUS_STATE_ENDED_RETENTION_HOURS = 24
