#
# Copyright (C) 2021-2022 by Yuki77394@Github, < https://github.com/yuki77394/SWAGGYHELPER >.
# This file is part of < https://github.com/Yuki77394/SWAGGYHELPER > project,
# and is released under the "MIT License".
# Please see < https://github.com/Yuki77394/SWAGGYHELPER/blob/main/LICENSE >
# All rights reserved.
#
"""SWAGGYHELPER — THE centralized logger system.
=====================================================================

This module is the ONLY place in the whole bot that is allowed to send
messages to the configured logger group (``config.LOGGER_ID``).  Every
feature event — bot lifecycle, channel registration, settings changes,
moderation deletions, Create Post activity, failed operations — is
reported through the helpers in this file, in one consistent format.

What replaced what
---------------------------------------------------------------------
The previous generations of logging were removed and folded into here:

* ``utils/activity_logger.py`` (the old "activity logger" with the
  ``/logger`` master toggle ``is_on_off(2)``) — REMOVED.  Its event
  helpers were rebuilt here with the SAME names and signatures, so call
  sites and tests keep working.
* ``plugins/sudo/logger.py`` (the ``/logger enable|disable`` command) —
  REMOVED.  Logging is always on when LOGGER_ID is configured; there is
  deliberately no switch that could silently disable the audit trail.
* The detail message that ``utils/deletion_audit.py`` used to send to
  LOGGER_ID (and its edit-on-result flow) — REPLACED by the unified
  "POST DELETED" log in this module (see ``send_post_deletion_log``).
  The deletion ARCHIVE (forwarding originals to AUDIT_CHANNEL_ID) is an
  independent feature and stays untouched in deletion_audit.py.
* The history-scan recovery helpers (``scan_logger_group_tags``,
  ``find_delivered_event_tag``, ``find_delivered_deletion_log``,
  ``find_delivered_log_message`` and the ``SCAN_*`` result codes) —
  REMOVED.  Recovery no longer inspects Telegram history: MongoDB is
  the source of truth for deletion-log delivery state (see
  ``utils/deletion_audit.py``).  Every log message still carries its
  persistent ``EK:<tag>`` line (``append_event_tag``) so an operator —
  or any future verifier — can identify the exact event a delivered log
  belongs to by EXACT token match (``find_event_tag_in_text``), never
  substring guessing.

Delivery responsibilities
---------------------------------------------------------------------
This module is deliberately only the TRANSPORT + formatting layer: it
sends text to the logger group and reports an honest per-send OUTCOME
(``_send_with_outcome`` → "sent" / "failed" / "uncertain" plus the
delivered Telegram message id).  All persistent delivery state — the
``pending`` / ``sending`` / ``sent`` / ``uncertain`` records, atomic
claims and startup recovery — lives in MongoDB and is owned by
``utils/deletion_audit.py``.

Reliability contract (never crash the bot)
---------------------------------------------------------------------
* If ``config.LOGGER_ID`` is 0 / missing, every helper silently no-ops.
* Telegram ``FloodWait``: waits of up to ``MAX_FLOODWAIT_SLEEP`` seconds
  are slept out once and the send is retried once; longer waits are
  abandoned (logged locally) instead of stalling a handler.
* Any ``RPCError`` / network error / unexpected exception is caught and
  reported to the application logger (``log.txt`` / console).  Callers
  are NEVER disturbed: every public helper returns ``False`` on failure
  and never raises.
* Duplicate protection — event identifiers only, NO time windows.
  Every genuine event is logged: a setting toggled twice, two Create
  Post publications by the same user, a schedule paused again — all of
  them produce their own log, even when several happen within the same
  second.  A send is suppressed ONLY when the caller supplies a
  RELIABLE event-specific identifier (``event_id``) that was already
  delivered in this process — i.e. the same actual event being
  processed more than once (double-fired update, retried handler).
  Callers without such an identifier pass nothing and are always
  logged.  The post-deletion log additionally claims its event in
  MongoDB (the ``deletion_log_delivery`` record — the persistent
  delivery state owned by ``deletion_audit.py``) so a worker retry
  after a restart cannot send a second "deleted" message for the same
  post; the claim is released again when delivery definitely failed,
  and an attempt interrupted by a crash is recovered from the MongoDB
  delivery state by the startup sweep and the periodic retry worker —
  Telegram history is never consulted — so a log is never silently
  lost.
* Event-key identification — every post-deletion log carries a unique,
  PERSISTENT ``event_key`` tag (``EK:<16 hex chars>``, derived
  deterministically from the audit record's event key + log kind) in a
  compact code-span line at the end of the message.  The tag survives
  restarts (it is recomputable from MongoDB) and stays searchable in
  the logger group forever.  It is identification metadata: an
  operator — or any verifier — ties a delivered log to its EXACT
  MongoDB delivery record by EXACT token match
  (``find_event_tag_in_text``), never substring guessing.  Delivery
  state itself lives ONLY in MongoDB; nothing ever scans Telegram
  history to decide whether a log still needs to be sent.
* HTML safety: every user-controlled string (names, previews, reasons)
  is HTML-escaped before being embedded; long previews are truncated to
  ``MAX_PREVIEW`` characters on a UTF-16-safe boundary.
* Credential safety: no API keys, bot tokens, session strings or Mongo
  URIs are ever passed to or emitted by this module.
"""

import asyncio
import hashlib
import html
import re
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

import config
from pyrogram.errors import FloodWait, RPCError

from SWAGGYMUSIC.logging import LOGGER
from SWAGGYMUSIC.utils.text_style import (
    SYM_ADD,
    SYM_CONFIG,
    SYM_LIST,
    SYM_OFF,
    SYM_ON,
    SYM_PROGRESS,
    SYM_REMOVE,
    SYM_SECTION,
    SYM_SUB,
    SYM_WARN,
    small_caps as _sc,
)

log = LOGGER("SWAGGYMUSIC.logger")


# ---------------------------------------------------------------------------
# Tuning
# ---------------------------------------------------------------------------

# In-process event-identifier memory (same scale as the policy verdict LRUs).
_DELIVERED_MAX = 10_000
_DELIVERED_EVENTS: "OrderedDict[Tuple, None]" = OrderedDict()

# Telegram message limit is 4096 characters; keep logs comfortably inside it.
MAX_LOG_TEXT = 3800
# Preview length for deleted-post logs.
MAX_PREVIEW = 600
# A FloodWait up to this many seconds is slept out once (then retried once).
MAX_FLOODWAIT_SLEEP = 10

# Honest per-send outcomes returned by the transport layer
# (``_send_with_outcome``):
#   "sent"     — Telegram ACCEPTED the message (message id returned).
#   "failed"   — Telegram definitely did NOT deliver (it refused the
#                send: RPCError, or a FloodWait too long to sleep out).
#   "uncertain"— the outcome is UNKNOWN (connection lost mid-send and
#                similar); the message MAY have been delivered.
OUTCOME_SENT = "sent"
OUTCOME_FAILED = "failed"
OUTCOME_UNCERTAIN = "uncertain"

# Friendly names for deletion sources (the feature responsible).
_SOURCE_LABELS = {
    "SETDELAY": "Set Delay (auto-delete)",
    "AUTODELETE_WORKER": "Set Delay (auto-delete worker)",
    "SETGAP": "Post Gap Control",
    "SETANONYMOUS": "Anonymous Post Protection",
    "SETLINK": "Link Restriction",
    "SETLINK_ALBUM": "Link Restriction (album)",
    "SETFORWARD": "Forward Post Remover",
    "BANNEDWORDS": "Banned Words",
    "APPROVALMODE": "Approval Mode",
    "LOGGER": "Logger",
}

# Human-readable deletion reasons (record.reason → text). Reasons carrying
# dynamic data (the matched banned word) build their line from record details.
_REASON_LABELS = {
    "GAP_REJECT": _sc("Post gap violation (/setgap)"),
    "SETDELAY_EXPIRED": _sc("Auto-delete delay expired (/setdelay)"),
    "GAP_REJECT_RETRY": _sc("Post gap violation (/setgap) — delayed retry"),
    "ANON_REJECT_RETRY": _sc("Anonymous post rejected — delayed retry"),
    "LINK_REJECT_RETRY": _sc("Prohibited link rejected — delayed retry"),
    "FORWARD_REJECT_RETRY": _sc("Forwarded post rejected — delayed retry"),
    "ANON_REJECT": _sc("Anonymous post not allowed (/setanonymous)"),
    "LINK_BLOCKED": _sc("Prohibited link detected (/setlink)"),
    "LINK_ALBUM_ITEM": _sc("Album contained a prohibited link (/setlink)"),
    "FORWARD_BLOCKED": _sc("Forwarded post not allowed (/setforward)"),
    "BANNED_WORD": _sc("Banned word detected (/bannedwords)"),
    "BANNED_WORD_ALBUM": _sc("Album contained a banned word (/bannedwords)"),
    "APPROVAL_NO_ALLOWED_USERNAME": _sc("Mentioned usernames not approved (Approval Mode)"),
    "APPROVAL_ALBUM_ITEM": _sc("Album rejected by Approval Mode"),
}

# Status lines per deletion-log kind (static logger vocabulary → small-caps).
_KIND_HEADERS = {
    "deleted": SYM_REMOVE + " <b>" + _sc("Post Deleted In Channel") + "</b>",
    "pending_retry": SYM_PROGRESS + " <b>" + _sc("Post Deletion Pending — Retry Queued") + "</b>",
    "failed": SYM_WARN + " <b>" + _sc("Post Deletion Failed") + "</b>",
}
_KIND_STATUS = {
    "deleted": "DELETED",
    "pending_retry": "PENDING RETRY",
    "failed": "FAILED",
}


# ---------------------------------------------------------------------------
# Same-event dedup — event identifiers only, no time windows
# ---------------------------------------------------------------------------

def _claim_event(event_id: Tuple) -> bool:
    """Claim the delivery slot for a RELIABLE event-specific identifier.

    False only when the SAME identifier was already DELIVERED earlier in
    this process — the signature of one actual event being processed
    more than once (double-fired update, retried handler).  There is
    deliberately no time window: identifiers are only claimed for
    events that a single concrete object identifies (a post's message
    id, a MongoDB event key), so the same identifier can never belong to
    a later, different event.  Never raises.
    """
    try:
        if event_id in _DELIVERED_EVENTS:
            return False
        _DELIVERED_EVENTS[event_id] = None
        _DELIVERED_EVENTS.move_to_end(event_id)
        while len(_DELIVERED_EVENTS) > _DELIVERED_MAX:
            _DELIVERED_EVENTS.popitem(last=False)
        return True
    except Exception:
        return True


def _release_event(event_id: Tuple) -> None:
    """Give a claimed event identifier back after a FAILED delivery.

    A log that never reached the logger group must not stay registered
    as delivered — otherwise the legitimate retry of the same event
    would be swallowed as a duplicate.  Never raises.
    """
    try:
        _DELIVERED_EVENTS.pop(event_id, None)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Persistent event-key tags — the exact identity of one log message
# ---------------------------------------------------------------------------

# The exact event-key tag embedded in every post-deletion log message:
# ``EK:<16 hex chars>`` inside a compact code-span line.  The tag is
# deterministic (recomputable from the MongoDB delivery record at any
# time) and unique per (event, kind).  The log TEXT is transport only —
# delivery state lives in MongoDB — but the embedded tag still lets an
# operator (or any verifier) match a delivered message to its exact
# event by EXACT token equality (``find_event_tag_in_text``), never by
# substring guessing.
EVENT_TAG_PREFIX = "EK:"
_TAG_TOKEN_LENGTH = 16

def deletion_log_event_tag(event_key: str, kind: str) -> str:
    """The unique, persistent tag of ONE post-deletion log.

    Deterministic SHA-256 over ``event_key`` (the audit record's
    ``chat_id:message_id``) + the log kind — recomputable at any time
    after a restart, so a delivered log can always be tied back to its
    MongoDB delivery record.  One tag per (event, kind): a "deleted"
    log and a "failed" log of the same post are distinct events with
    distinct tags.

    16 hex chars → 64 bits — collision-proof for any realistic audit
    volume, and compact enough to embed in every log message.
    """
    raw = f"v1|log|{event_key}|{kind}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:_TAG_TOKEN_LENGTH]


def alert_event_tag(event_key: str) -> str:
    """The persistent tag of ONE archive-failure alert (same scheme)."""
    raw = f"v1|alert|{event_key}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:_TAG_TOKEN_LENGTH]


def append_event_tag(text: str, tag: str, *, max_len: int = MAX_LOG_TEXT) -> str:
    """Append the compact event-key line to a log text.

    The line with the ``<code>EK:<tag></code>`` tag is metadata-safe: plain ASCII
    inside a code span, HTML-clean, visually subordinate, and readable
    in Telegram clients after any restart.  The base text is truncated
    FIRST so the tag line always survives inside ``max_len`` (a
    truncated-off tag would defeat the log's identification).
    """
    line = SYM_PROGRESS + f"\n\n<code>{EVENT_TAG_PREFIX}{tag}</code>"
    room = max_len - len(line)
    if room < 0:
        room = 0
    return str(text)[:room] + line


def _event_tag_pattern(tag: str) -> "re.Pattern":
    """Regex that matches the EXACT tag token — and nothing similar.

    Lookarounds forbid surrounding alphanumerics, so a tag never
    matches inside a longer run (another tag, a bigger id, a hex blob):
    this is exact-token equality, never substring matching.
    """
    needle = re.escape(f"{EVENT_TAG_PREFIX}{tag}")
    return re.compile(rf"(?<![0-9a-zA-Z]){needle}(?![0-9a-zA-Z])")


def find_event_tag_in_text(text: str, tag: str) -> bool:
    """True only when ``text`` contains the EXACT event-key token ``tag``.

    ``EK:<tag>`` embedded in a longer alphanumeric run (e.g. a similar
    tag or a bigger number) does NOT match.  Never raises.
    """
    try:
        if not text or not tag:
            return False
        return bool(_event_tag_pattern(tag).search(str(text)))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Formatting helpers (moved here from the old activity_logger)
# ---------------------------------------------------------------------------

def _build_mention(user) -> str:
    """HTML ``<a href="tg://user?id=...">`` mention; escaped, never raises."""

    if user is None:
        return "Unknown User"

    try:
        name = (user.first_name or "").strip()
        if not name:
            name = (getattr(user, "last_name", None) or "").strip()
        if not name:
            name = "User"

        safe_name = html.escape(name, quote=False)
        user_id = int(user.id)
        return f'<a href="tg://user?id={user_id}">{safe_name}</a>'

    except Exception:
        return "Unknown User"


def _format_username(user) -> str:
    """``@username`` or ``Not Available``."""
    if user is None:
        return "Not Available"
    username = getattr(user, "username", None)
    return f"@{username}" if username else "Not Available"


# ---------------------------------------------------------------------------
# Timezone — every DISPLAYED timestamp is Asia/Kolkata (IST)
# ---------------------------------------------------------------------------
# Telegram entities, MongoDB records and scheduling logic keep working in
# UTC (datetime.utcnow / epoch seconds / timezone-aware UTC) — ONLY the
# human-readable display converts, through this one helper.  zoneinfo is
# used so the conversion is DST-correct by IANA rules (India has no DST,
# but the helper stays honest for any future zone change).

try:
    from zoneinfo import ZoneInfo

    _DISPLAY_TZ = ZoneInfo("Asia/Kolkata")
except Exception:  # tz database unavailable — fall back to the fixed offset
    _DISPLAY_TZ = timezone(timedelta(hours=5, minutes=30), name="IST")

# Label shown after every converted timestamp.
IST_LABEL = "IST"


def format_ist_timestamp(moment: Optional[datetime] = None) -> str:
    """A timezone-aware ``Asia/Kolkata`` timestamp for log entries.

    ``moment`` (None → now) may be naive-UTC or timezone-aware; naive
    values are interpreted as UTC because that is what the whole bot
    stores.  The result is ``YYYY-MM-DD HH:MM:SS IST`` — the date rolls
    over at IST midnight (21:30 UTC), never at UTC midnight.
    """
    try:
        dt = moment if moment is not None else datetime.now(timezone.utc)
        if not isinstance(dt, datetime):
            dt = datetime.fromtimestamp(int(dt), tz=timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S ") + IST_LABEL
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _format_timestamp() -> str:
    """IST display timestamp for every log entry (was UTC — see issue fix)."""
    return format_ist_timestamp()


def _format_channel_title(chat) -> str:
    """Escaped channel title, or ``Not Available``. Never raises.

    The BOT itself is never shown as a channel title: if the object
    passed in happens to be the bot (or any bot/user account), the
    neutral ``Not Available`` fallback is used — the bot's username
    (@…Bot) must never substitute for the real channel title.  The
    numeric channel ID is always reported separately by the logs, so a
    missing title stays visible as such.

    NOTE: the async event helpers do NOT use this directly any more —
    they use :func:`_channel_title`, which additionally FETCHES the real
    title via the bot client when the passed object is a channel ID or
    an incomplete object without one (see issue fix below).

    FIX (runtime-reproduced regression): the old DM fallback that used
    ``chat.first_name`` for non-channel chat types is GONE.  kurigram's
    ``Chat._parse()`` builds a ``Chat`` with ``type == ChatType.BOT`` for
    every bot parsed as a chat, and such an object has a ``first_name``
    (the bot's profile name) and NO ``title`` — so the old fallback put
    the BOT'S OWN NAME on the ``Channel:`` line.  Per the corrected
    behaviour, a channel title comes ONLY from ``Chat.title`` (or a
    successful fetch by id); a personal profile name is never a channel
    title, so a missing title stays "Not Available".
    """
    if chat is None:
        return "Not Available"
    try:
        # Never show the bot (or any user account) as a channel title.
        if _is_bot_object(chat):
            return "Not Available"
        title = getattr(chat, "title", None)
        if isinstance(title, str) and title.strip():
            return html.escape(title.strip(), quote=False)
    except Exception:
        pass
    return "Not Available"


def _format_channel_username(chat) -> str:
    """``@username`` for the channel, or ``Not Available``.

    The bot's own username is never shown here either — it would
    substitute the bot for the channel the log talks about.
    """
    if chat is None:
        return "Not Available"
    try:
        if _is_bot_object(chat):
            return "Not Available"
        username = getattr(chat, "username", None)
        if isinstance(username, str) and username.strip():
            return f"@{username.strip()}"
    except Exception:
        pass
    return "Not Available"


# ---------------------------------------------------------------------------
# Real channel titles — the logger FETCHES the actual chat when the
# passed value is an ID or an incomplete object (issue fix)
# ---------------------------------------------------------------------------
# The event helpers receive whatever the caller had at hand: a full Chat,
# an object that only carries an id, a bare channel id (schedule events),
# or a MongoDB audit record (deletion logs).  When the TITLE is missing
# from what was passed but a channel id IS available, the helper now
# fetches the real chat through the bot client once (bounded LRU + TTL
# cache, shared by all helpers) and shows its real ``.title``.  The bot's
# own username/name is NEVER used as a channel title: bot-shaped objects
# keep the neutral "Not Available" fallback, and a title that genuinely
# cannot be fetched shows "Unknown Channel" instead.

# Shown when a channel title is genuinely unfetchable (never the bot's
# username, never a placeholder number).
UNKNOWN_CHANNEL_LABEL = "Unknown Channel"

# Title cache: chat_id -> (expires_at, title|None, username|None).
_TITLE_CACHE_MAX = 2048
_TITLE_TTL = 600          # a fetched title is reused for 10 minutes
_TITLE_MISS_TTL = 60      # an unfetchable id is not retried for 1 minute
_TITLE_CACHE: "OrderedDict[int, Tuple[float, Optional[str], Optional[str]]]" = \
    OrderedDict()


def _is_bot_object(chat) -> bool:
    """True when ``chat`` is the bot itself (or any bot/user account).

    kurigram (2.2.25) ships TWO shapes that mean "the bot":

    * a ``User`` (the ``get_me()`` result, ``from_user`` of the bot's own
      messages) — carries ``is_self`` / ``is_bot``;
    * a ``Chat`` with ``type == ChatType.BOT`` — ``Chat._parse()`` builds
      this shape whenever a bot User is parsed AS a chat (``get_chat`` of
      the bot's id, the bot in DM contexts, ...) and the ``Chat`` class
      has NEITHER ``is_bot`` NOR ``is_self``.

    The previous check only looked at the User attributes, so bot-shaped
    ``Chat`` objects slipped through into the title/username formatting —
    exactly how the bot's own name and username ended up on the
    ``Channel:`` / ``Username:`` lines (runtime-reproduced before this
    fix; pinned by the regression tests).  Detection is now layered:

    1. ``is_self`` / ``is_bot`` on the object (User-shaped bots);
    2. ``type == BOT`` (Chat-shaped bots);
    3. the object's id equals the running client's own id (any shape).
    """
    if chat is None:
        return False
    try:
        if getattr(chat, "is_self", None) is True:
            return True
        if getattr(chat, "is_bot", None) is True:
            return True
        chat_type = getattr(chat, "type", None)
        if getattr(chat_type, "name", chat_type) in {"BOT", "ChatType.BOT"}:
            return True
        bot_id, _bot_username, _bot_name = _bot_identity()
        if bot_id:
            oid = getattr(chat, "id", None)
            if isinstance(oid, bool):
                oid = None
            try:
                if oid is not None and int(oid) == bot_id:
                    return True
            except (TypeError, ValueError):
                pass
    except Exception:
        return False
    return False


# The running bot's identity — (id, username, first_name) — resolved
# lazily from the live client and cached.  ``Client.id`` / ``Client.username``
# are populated once the client is started (``get_me()``); before that the
# id stays 0 and the id-based checks simply do not fire.
_BOT_SELF: Tuple[int, Optional[str], Optional[str]] = (0, None, None)


def _bot_identity() -> Tuple[int, Optional[str], Optional[str]]:
    """(id, username, display name) of the running bot — lazily cached.

    ``core/bot.py`` (``Alone.start``) sets ``app.id``, ``app.username``
    and ``app.name`` (= the bot's first + last name) right after
    ``get_me()``; ``app.first_name`` is deliberately checked first for
    compatibility with stub clients that expose it, falling back to
    ``app.name`` which is what the real runtime sets.  Nothing is cached
    until the id is known, so an unstarted client simply yields no
    identity and the identity-based checks do not fire.
    """
    global _BOT_SELF
    if _BOT_SELF[0]:
        return _BOT_SELF
    try:
        from SWAGGYMUSIC import app  # local import avoids import cycles
        bid = int(getattr(app, "id", 0) or 0)
        bu = getattr(app, "username", None)
        bot_username = (
            bu.strip().lstrip("@") if isinstance(bu, str) and bu.strip() else None
        )
        fn = getattr(app, "first_name", None)
        bot_name = fn.strip() if isinstance(fn, str) and fn.strip() else None
        if not bot_name:
            nm = getattr(app, "name", None)
            bot_name = nm.strip() if isinstance(nm, str) and nm.strip() else None
        if bid:
            _BOT_SELF = (bid, bot_username, bot_name)
    except Exception:
        pass
    return _BOT_SELF


def _looks_like_bot_title(value) -> bool:
    """True when a STORED title is actually the bot's own identity.

    Guards the second, independent leak path (also runtime-reproduced):
    MongoDB documents (schedule docs, deletion-audit records) carry a
    persisted ``channel_title`` which the logger used to show VERBATIM.
    If an earlier mis-resolved write stored the bot's username there,
    every log for that channel showed the bot instead of the channel —
    regardless of how correct the live fetch path is.  A stored value
    matching the running bot's username or profile name (with or without
    the leading ``@``, case-insensitive) is rejected and the caller
    re-resolves the real title by id.

    Deliberately NOT a heuristic: only an exact match against the live
    bot's own identity fires — real channels legitimately named
    "...Bot" are never touched.
    """
    if not isinstance(value, str):
        return False
    candidate = value.strip().lstrip("@").casefold()
    if not candidate:
        return False
    _bot_id, bot_username, bot_name = _bot_identity()
    if bot_username and candidate == bot_username.strip().lstrip("@").casefold():
        return True
    if bot_name and candidate == bot_name.casefold():
        return True
    return False


# ---------------------------------------------------------------------------
# TEMPORARY safe diagnostics — the channel-title resolution trail
# ---------------------------------------------------------------------------
# Flip to False to silence.  Each line shows EXACTLY the audit fields:
# input chat id, id resolved from the object, the resolved chat type,
# the resolved ``chat.title``, and the value finally inserted into the
# log message.  Only ids, type names and titles are emitted — the same
# strings the logger group already displays.  No API hashes, session
# strings, tokens or invite links ever pass through this helper.
_TITLE_DIAGNOSTICS = True


def _diag(event: str, *, input_id=None, resolved_id=None,
          chat_type=None, chat_title=None, final=None) -> None:
    """One INFO line per channel-title resolution (temporary, safe)."""
    if not _TITLE_DIAGNOSTICS:
        return
    try:
        log.info(
            "Logger title diag [%s] input_id=%s resolved_id=%s chat_type=%s "
            "chat_title=%r final=%r",
            event,
            input_id if input_id is not None else "-",
            resolved_id if resolved_id is not None else "-",
            getattr(chat_type, "name", chat_type) if chat_type is not None else "-",
            chat_title if chat_title else "-",
            final,
        )
    except Exception:
        pass


def _chat_id_of(chat) -> Optional[int]:
    """A usable (marked) channel id from a Chat object or an int. Never raises."""
    if chat is None or _is_bot_object(chat):
        return None
    if isinstance(chat, int):
        return chat if chat else None
    try:
        cid = int(getattr(chat, "id", 0) or 0)
    except (TypeError, ValueError):
        return None
    return cid if cid else None


async def _fetch_chat_info(chat_id) -> Tuple[Optional[str], Optional[str]]:
    """(title, username) of ``chat_id`` via the bot client — cached, never raises.

    One ``app.get_chat`` call serves BOTH the title and the username
    lines.  Only real, non-empty strings are accepted (a mock/preview
    object with non-string attributes is treated as "not fetched").
    Failures are negative-cached briefly so a flapping channel does not
    turn every log line into an API call.
    """
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return None, None
    if not cid:
        return None, None

    now = time.monotonic()
    cached = _TITLE_CACHE.get(cid)
    if cached is not None:
        expires_at, title, username = cached
        if expires_at > now:
            _TITLE_CACHE.move_to_end(cid)
            return title, username
        _TITLE_CACHE.pop(cid, None)

    title: Optional[str] = None
    username: Optional[str] = None
    try:
        from SWAGGYMUSIC import app  # local import avoids import cycles
        get_chat = getattr(app, "get_chat", None)
        if get_chat is not None:
            chat = await get_chat(cid)
            if _is_bot_object(chat):
                # The id resolved to the bot itself (e.g. a wrong id in a
                # stored record): never accept the bot as the channel.
                _diag("fetch rejected bot identity", input_id=cid,
                      resolved_id=cid,
                      chat_type=getattr(chat, "type", None))
            else:
                raw_title = getattr(chat, "title", None)
                if isinstance(raw_title, str) and raw_title.strip():
                    title = raw_title.strip()
                raw_username = getattr(chat, "username", None)
                if isinstance(raw_username, str) and raw_username.strip():
                    username = raw_username.strip()
                _diag("fetch ok", input_id=cid, resolved_id=getattr(chat, "id", cid),
                      chat_type=getattr(chat, "type", None), chat_title=title)
    except Exception as exc:
        # Never disturb the caller; never log channel-specific secrets
        # (there are none here — a chat id and the library error name).
        log.debug(
            "Logger title fetch failed for %s: %s", cid, type(exc).__name__,
        )
        _diag("fetch failed", input_id=cid, resolved_id=cid,
              chat_title=None)

    _TITLE_CACHE[cid] = (
        now + (_TITLE_TTL if title else _TITLE_MISS_TTL), title, username,
    )
    while len(_TITLE_CACHE) > _TITLE_CACHE_MAX:
        _TITLE_CACHE.popitem(last=False)
    return title, username


async def _channel_title(chat, *, chat_id=None) -> str:
    """The REAL channel title for ANY logger input — escaped, never raises.

    Order of preference:

    1. a real title on the passed object (unchanged legacy behaviour);
    2. when the object is a channel ID or an incomplete object that only
       carries an id — fetch the actual chat via the bot client and show
       its real ``.title`` (TTL-cached across all helpers);
    3. the bot (or any bot/user account) → ``Not Available`` — the bot's
       username must never substitute for a channel title (unchanged);
    4. genuinely unfetchable → ``Unknown Channel``.
    """
    input_id = _chat_id_of(chat)
    if input_id is None and chat_id is not None:
        input_id = _chat_id_of(chat_id)

    if chat is not None and not _is_bot_object(chat):
        title = _format_channel_title(chat)
        if title != "Not Available":
            _diag("title from object", input_id=input_id,
                  resolved_id=input_id,
                  chat_type=getattr(chat, "type", None),
                  chat_title=title, final=title)
            return title

    cid = input_id
    if cid is not None:
        fetched_title, _fetched_username = await _fetch_chat_info(cid)
        if fetched_title:
            escaped = html.escape(fetched_title, quote=False)
            _diag("title fetched by id", input_id=input_id, resolved_id=cid,
                  chat_title=fetched_title, final=escaped)
            return escaped

    final = (
        "Not Available"
        if chat is not None and _is_bot_object(chat)
        else UNKNOWN_CHANNEL_LABEL
    )
    _diag("title unresolved", input_id=input_id, resolved_id=cid,
          chat_title=None, final=final)
    return final


async def _channel_username(chat, *, chat_id=None) -> str:
    """``@username`` for the channel — fetched like :func:`_channel_title`.

    The bot's username is never shown (bot-shaped objects keep the
    neutral ``Not Available``); when the passed object is incomplete, the
    username comes from the same cached fetch the title uses.
    """
    if chat is not None and not _is_bot_object(chat):
        username = _format_channel_username(chat)
        if username != "Not Available":
            return username

    cid = _chat_id_of(chat)
    if cid is None and chat_id is not None:
        cid = _chat_id_of(chat_id)
    if cid is not None:
        _fetched_title, fetched_username = await _fetch_chat_info(cid)
        if fetched_username:
            return f"@{fetched_username}"

    if chat is not None and _is_bot_object(chat):
        return "Not Available"
    return "Not Available"


def _format_channel_id(chat) -> int:
    """Numeric channel ID, or 0 if unavailable (bot objects are never a
    channel — their id must not masquerade as a ``Channel ID``)."""
    if chat is None or _is_bot_object(chat):
        return 0
    try:
        return int(getattr(chat, "id", 0))
    except Exception:
        return 0


def _format_user_id(user) -> str:
    """Numeric user ID as a string, or ``Not Available``."""
    if user is None:
        return "Not Available"
    try:
        return str(int(getattr(user, "id", 0)))
    except Exception:
        return "Not Available"


def _format_duration(seconds: int) -> str:
    """Seconds → human-readable duration ("3 seconds", "22 hours", ...)."""

    try:
        seconds = int(seconds)
    except Exception:
        return str(seconds)

    if seconds <= 0:
        return "0 seconds"
    if seconds < 60:
        return f"{seconds} second{'s' if seconds != 1 else ''}"
    if seconds < 3600:
        minutes = seconds // 60
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours = seconds // 3600
    return f"{hours} hour{'s' if hours != 1 else ''}"


def _escape(value) -> str:
    """HTML-escape any value for safe embedding in a log message."""
    try:
        return html.escape(str(value), quote=False)
    except Exception:
        return ""


def _short_preview(text: Optional[str], limit: int = MAX_PREVIEW) -> str:
    """Truncate a preview on a UTF-16-safe boundary (Telegram entity rule)."""
    if not text:
        return ""
    try:
        data = text.encode("utf-16-le")
        if len(data) <= limit * 2:
            return text
        cut = data[: limit * 2]
        # do not split a surrogate pair in half
        if len(cut) % 2:
            cut = cut[:-1]
        out = cut.decode("utf-16-le", errors="replace")
        return out.rstrip() + "…"
    except Exception:
        return str(text)[:limit]


def _source_label(source: Optional[str]) -> str:
    if not source:
        return "Unknown"
    return _SOURCE_LABELS.get(str(source), _escape(source))


def _message_preview_parts(message) -> Tuple[str, str]:
    """(preview_text, media_type) of a post — the SAME content rules the
    post-deletion log uses: text, else caption, else the media type."""
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    if not isinstance(text, str):
        text = str(text)
    media_name = getattr(getattr(message, "media", None), "name", None)
    media_type = media_name if isinstance(media_name, str) else "text"
    return text.strip(), media_type


def _message_preview_line(message) -> str:
    """The escaped, safely truncated ``Preview:`` value for one post.

    A post without text (photo/video/document …) previews as
    ``[<media type>]`` — the same fallback wording as the deletion log.
    """
    preview, media_type = _message_preview_parts(message)
    if not preview:
        preview = f"[{media_type}]" if media_type and media_type != "text" else "[media post]"
    return _escape(_short_preview(preview))


def reason_line(record: dict) -> str:
    """The human-readable ``Reason:`` line for a deletion event."""
    reason = str((record or {}).get("reason") or "UNKNOWN")
    details = (record or {}).get("details") or {}
    if reason == "BANNED_WORD":
        matched = details.get("matched")
        if matched:
            return f'{_sc("Banned word detected")}: "{_escape(matched)}"'
    if reason == "BANNED_WORD_ALBUM":
        matched = details.get("matched")
        if matched:
            return f'{_sc("Album contained the banned word")}: "{_escape(matched)}"'
    return _REASON_LABELS.get(reason, _escape(reason.replace("_", " ").title()))


# ---------------------------------------------------------------------------
# Core sender — every helper below routes through this single function.
# ---------------------------------------------------------------------------

async def _send_with_outcome(text: str) -> Tuple[str, Optional[int]]:
    """THE single Telegram send to the logger group + honest outcome.

    Returns ``(OUTCOME_SENT, message_id)`` when Telegram ACCEPTED the
    message, ``(OUTCOME_FAILED, None)`` when Telegram definitely did
    NOT deliver (it refused: RPCError, or a FloodWait too long to sleep
    out), and ``(OUTCOME_UNCERTAIN, None)`` when the outcome is unknown
    (connection lost mid-send and similar — the message MAY have been
    delivered).  Never raises.
    """
    try:
        logger_id = int(getattr(config, "LOGGER_ID", 0) or 0)
    except Exception:
        logger_id = 0
    if not logger_id:
        # Nothing can ever be delivered without a logger group — a
        # definite non-delivery, not an ambiguity.
        return OUTCOME_FAILED, None

    async def _send():
        from SWAGGYMUSIC import app  # local import avoids import cycles

        return await app.send_message(
            chat_id=logger_id,
            text=text[:MAX_LOG_TEXT],
            disable_web_page_preview=True,
        )

    try:
        sent = await _send()
        return OUTCOME_SENT, getattr(sent, "id", None)

    except FloodWait as exc:
        wait = int(getattr(exc, "value", 0) or 0)
        if 0 < wait <= MAX_FLOODWAIT_SLEEP:
            await asyncio.sleep(wait + 1)
            try:
                sent = await _send()
                return OUTCOME_SENT, getattr(sent, "id", None)
            except RPCError:
                return OUTCOME_FAILED, None
            except Exception:
                # Telegram MAY have accepted the retry — unknown.
                return OUTCOME_UNCERTAIN, None
        log.warning(
            "Log send skipped (FloodWait %ss): %.80s",
            wait, text.replace("\n", " "),
        )
        return OUTCOME_FAILED, None
    except RPCError as exc:
        log.warning(
            "Log send failed (%s): %.80s",
            type(exc).__name__, text.replace("\n", " "),
        )
        return OUTCOME_FAILED, None
    except Exception as exc:
        # Never crash the caller. The outcome is unknown, not definitely
        # failed: the connection may have dropped after Telegram accepted.
        log.warning(
            "Logger send outcome unknown: %s: %s", type(exc).__name__, exc,
        )
        return OUTCOME_UNCERTAIN, None


async def send_log(text: str, *, event_id: Optional[Tuple] = None) -> bool:
    """Send ``text`` to ``config.LOGGER_ID`` — THE single point of entry.

    Every event helper in this module calls this; nothing else in the
    codebase may call ``app.send_message(LOGGER_ID, ...)`` directly.

    ``event_id`` is optional and must only be passed when a RELIABLE
    event-specific identifier exists (a post's message id, a MongoDB
    event key) — two sends with the same ``event_id`` are one actual
    event processed twice, so the second is suppressed.  WITHOUT an
    identifier every call is sent: repeated setting changes, multiple
    Create Post publications and schedule pause/resume cycles are all
    genuine events and are never deduplicated.

    Returns True when Telegram accepted the message, False when logging
    is disabled, suppressed as a same-event duplicate, or the send
    failed/ended uncertain.  A failed send releases its event slot, so
    retrying the same event later is always possible; a delivered send
    keeps it, which is what suppresses true duplicates.  Never raises.
    """
    if event_id is not None and not _claim_event(event_id):
        return False

    delivered = False
    try:
        outcome, _message_id = await _send_with_outcome(text)
        delivered = outcome == OUTCOME_SENT
        return delivered
    finally:
        # A failed delivery must not keep the event slot: the same event
        # may legitimately be retried (and then delivered). Only success
        # makes the slot stick.
        if event_id is not None and not delivered:
            _release_event(event_id)


# ---------------------------------------------------------------------------
# Event helpers — one per logical event.  Each builds its text and
# delegates to send_log().
# ---------------------------------------------------------------------------

async def log_user_start(user) -> None:
    """A user started the bot (private /start)."""

    text = (
        f"{_build_mention(user)} ᴊᴜsᴛ sᴛᴀʀᴛᴇᴅ ᴛʜᴇ ʙᴏᴛ.\n\n"
        f"<b>{_sc('User ID')} :</b> <code>{int(getattr(user, 'id', 0))}</code>\n"
        f"<b>{_sc('Username')} :</b> {_format_username(user)}"
    )
    await send_log(text)


async def log_bot_started(app_client) -> bool:
    """The bot finished booting — identity summary to the logger group.

    Returns True when the message was delivered.  ``core/bot.py`` uses the
    return value as its startup health gate (it exits when the logger
    group is unreachable), so this deliberately returns False both when
    LOGGER_ID is unset and when the send failed.
    """
    try:
        name = getattr(app_client, "name", None) or "Bot"
        username = getattr(app_client, "username", None)
        bot_id = int(getattr(app_client, "id", 0) or 0)
    except Exception:
        name, username, bot_id = "Bot", None, 0

    text = (
        SYM_SECTION + " <b>" + _sc("Bot Started") + "</b>\n\n"
        f"<b>{_sc('Bot')}:</b> {_escape(name)}\n"
        f"<b>{_sc('Bot ID')}:</b> <code>{bot_id}</code>\n"
        f"<b>{_sc('Username')}:</b> {'@' + username if username else 'Not Available'}\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    return await send_log(text)


async def log_bot_added_to_channel(chat, *, actor=None) -> None:
    """The bot was added to (or promoted in) a chat — channel info + ID."""

    if chat is None or _is_bot_object(chat):
        # The bot is never a channel: a bot-shaped object here means the
        # caller passed the wrong peer — logging it would put the bot's
        # own identity on the Channel line. Skip instead (never raises).
        return

    text = (
        SYM_ADD + " <b>" + _sc("Bot Added To Channel") + "</b>\n\n"
        f"<b>{_sc('Channel')}:</b> {await _channel_title(chat)}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{_format_channel_id(chat)}</code>\n"
        f"<b>{_sc('Username')}:</b> {await _channel_username(chat)}\n"
        f"<b>{_sc('Type')}:</b> {_escape(getattr(getattr(chat, 'type', None), 'name', 'Unknown'))}"
    )
    if actor is not None:
        text += (
            f"\n\n<b>{_sc('Added By')}:</b> {_build_mention(actor)}\n"
            f"<b>{_sc('User ID')}:</b> <code>{_format_user_id(actor)}</code>"
        )
    text += f"\n\n<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    await send_log(text)


# Channels whose first activity was already reported in this process.
_CHANNEL_SEEN_MAX = 2048
_CHANNELS_SEEN: "OrderedDict[int, None]" = OrderedDict()


async def log_channel_first_seen(chat) -> None:
    """Channel information + ID — once per channel per process.

    Telegram does not reliably notify bots that they were added to a
    channel, so the first post/command the bot processes there doubles
    as the registration event. Bounded LRU keeps this at zero cost for
    channels already reported.
    """
    try:
        chat_id = int(getattr(chat, "id", 0) or 0)
    except Exception:
        return
    if not chat_id:
        return
    if _is_bot_object(chat):
        # The bot itself is never "a channel first seen" — a bot-shaped
        # object reaching this handler must not register the bot as a
        # channel nor put its name/username on the Channel line.
        return
    if chat_id in _CHANNELS_SEEN:
        return
    _CHANNELS_SEEN[chat_id] = None
    _CHANNELS_SEEN.move_to_end(chat_id)
    while len(_CHANNELS_SEEN) > _CHANNEL_SEEN_MAX:
        _CHANNELS_SEEN.popitem(last=False)

    text = (
        SYM_SECTION + " <b>" + _sc("Channel Registered") + "</b>\n\n"
        f"<b>{_sc('Channel')}:</b> {await _channel_title(chat)}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{chat_id}</code>\n"
        f"<b>{_sc('Username')}:</b> {await _channel_username(chat)}\n\n"
        + _sc("The bot processed its first activity in this channel.") + "\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(text)


async def log_setdelay_change(
    chat, user, status: str, *,
    delay_value: Optional[str] = None,
    old_value: Optional[str] = None,
    source: str = "CHANNEL",
) -> None:
    """A /setdelay state change for a specific channel (ENABLED/UPDATED/DISABLED)."""

    ch_title = await _channel_title(chat)
    ch_id = _format_channel_id(chat)
    ch_uname = await _channel_username(chat)
    actor = _build_mention(user) if user is not None else "Channel Admin"
    actor_id = _format_user_id(user)

    if status == "ENABLED":
        header = SYM_ON + " <b>" + _sc("Setdelay Enabled") + "</b>"
        value_line = f"<b>{_sc('Delay')}:</b> <code>{delay_value or 'N/A'}</code>\n\n"
    elif status == "DISABLED":
        header = SYM_OFF + " <b>" + _sc("Setdelay Disabled") + "</b>"
        value_line = ""
    elif status == "UPDATED":
        header = SYM_CONFIG + " <b>" + _sc("Setdelay Updated") + "</b>"
        value_line = (
            f"<b>{_sc('Previous Delay')}:</b> <code>{old_value or 'N/A'}</code>\n"
            f"<b>{_sc('New Delay')}:</b> <code>{delay_value or 'N/A'}</code>\n\n"
        )
    else:
        header = f"<b>{_sc('Setdelay')} {_escape(status)}</b>"
        value_line = ""

    text = (
        f"{header}\n\n"
        f"<b>{_sc('Source')}:</b> {_escape(source)}\n\n"
        f"<b>{_sc('Channel')}:</b> {ch_title}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{ch_id}</code>\n"
        f"<b>{_sc('Username')}:</b> {ch_uname}\n\n"
        f"<b>{_sc('Changed By')}:</b> {actor}\n"
        f"<b>{_sc('User ID')}:</b> <code>{actor_id}</code>\n\n"
        f"{value_line}"
        f"<b>{_sc('Status')}:</b> {_escape(status)}\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(text)


async def log_setgap_change(
    chat, user, status: str, *,
    gap_value: Optional[str] = None,
    old_value: Optional[str] = None,
    source: str = "CHANNEL",
) -> None:
    """A /setgap state change for a specific channel (ENABLED/UPDATED/DISABLED)."""

    ch_title = await _channel_title(chat)
    ch_id = _format_channel_id(chat)
    ch_uname = await _channel_username(chat)
    actor = _build_mention(user) if user is not None else "Channel Admin"
    actor_id = _format_user_id(user)

    if status == "ENABLED":
        header = SYM_ON + " <b>" + _sc("Setgap Enabled") + "</b>"
        value_line = f"<b>{_sc('Gap')}:</b> <code>{gap_value or 'N/A'}</code>\n\n"
    elif status == "DISABLED":
        header = SYM_OFF + " <b>" + _sc("Setgap Disabled") + "</b>"
        value_line = ""
    elif status == "UPDATED":
        header = SYM_CONFIG + " <b>" + _sc("Setgap Updated") + "</b>"
        value_line = (
            f"<b>{_sc('Previous Gap')}:</b> <code>{old_value or 'N/A'}</code>\n"
            f"<b>{_sc('New Gap')}:</b> <code>{gap_value or 'N/A'}</code>\n\n"
        )
    else:
        header = f"<b>{_sc('Setgap')} {_escape(status)}</b>"
        value_line = ""

    text = (
        f"{header}\n\n"
        f"<b>{_sc('Source')}:</b> {_escape(source)}\n\n"
        f"<b>{_sc('Channel')}:</b> {ch_title}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{ch_id}</code>\n"
        f"<b>{_sc('Username')}:</b> {ch_uname}\n\n"
        f"<b>{_sc('Changed By')}:</b> {actor}\n"
        f"<b>{_sc('User ID')}:</b> <code>{actor_id}</code>\n\n"
        f"{value_line}"
        f"<b>{_sc('Status')}:</b> {_escape(status)}\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(text)


async def log_setlink_change(
    chat, user, status: str, *, source: str = "CHANNEL",
) -> None:
    """A /setlink (Link Restriction) state change for a channel."""

    header = (
        SYM_ON + " <b>" + _sc("Link Restriction Enabled") + "</b>" if status == "ENABLED"
        else SYM_OFF + " <b>" + _sc("Link Restriction Disabled") + "</b>" if status == "DISABLED"
        else f"<b>{_sc('Link Restriction')} {_escape(status)}</b>"
    )
    text = (
        f"{header}\n\n"
        f"<b>{_sc('Source')}:</b> {_escape(source)}\n\n"
        f"<b>{_sc('Channel')}:</b> {await _channel_title(chat)}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{_format_channel_id(chat)}</code>\n"
        f"<b>{_sc('Username')}:</b> {await _channel_username(chat)}\n\n"
        f"<b>{_sc('Changed By')}:</b> {_build_mention(user) if user is not None else 'Channel Admin'}\n"
        f"<b>{_sc('User ID')}:</b> <code>{_format_user_id(user)}</code>\n\n"
        f"<b>{_sc('Status')}:</b> {_escape(status)}\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(text)


async def log_setforward_change(
    chat, user, status: str, *, source: str = "CHANNEL",
) -> None:
    """A /setforward (Forward Post Remover) state change for a channel."""

    header = (
        SYM_ON + " <b>" + _sc("Forward Post Remover Enabled") + "</b>" if status == "ENABLED"
        else SYM_OFF + " <b>" + _sc("Forward Post Remover Disabled") + "</b>" if status == "DISABLED"
        else SYM_SUB + f" <b>{_sc('Forward Post Remover')} {_escape(status)}</b>"
    )
    text = (
        f"{header}\n\n"
        f"<b>{_sc('Source')}:</b> {_escape(source)}\n\n"
        f"<b>{_sc('Channel')}:</b> {await _channel_title(chat)}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{_format_channel_id(chat)}</code>\n"
        f"<b>{_sc('Username')}:</b> {await _channel_username(chat)}\n\n"
        f"<b>{_sc('Changed By')}:</b> {_build_mention(user) if user is not None else 'Channel Admin'}\n"
        f"<b>{_sc('User ID')}:</b> <code>{_format_user_id(user)}</code>\n\n"
        f"<b>{_sc('Status')}:</b> {_escape(status)}\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(text)


async def log_setanonymous_change(
    chat, user, status: str, *, source: str = "CHANNEL",
) -> None:
    """A /setanonymous (Anonymous Post protection) state change for a channel."""

    header = (
        SYM_ON + " <b>" + _sc("Anonymous Post Protection Enabled") + "</b>" if status == "ENABLED"
        else SYM_OFF + " <b>" + _sc("Anonymous Post Protection Disabled") + "</b>" if status == "DISABLED"
        else SYM_SUB + f" <b>{_sc('Anonymous Post Protection')} {_escape(status)}</b>"
    )
    text = (
        f"{header}\n\n"
        f"<b>{_sc('Source')}:</b> {_escape(source)}\n\n"
        f"<b>{_sc('Channel')}:</b> {await _channel_title(chat)}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{_format_channel_id(chat)}</code>\n"
        f"<b>{_sc('Username')}:</b> {await _channel_username(chat)}\n\n"
        f"<b>{_sc('Changed By')}:</b> {_build_mention(user) if user is not None else 'Channel Admin'}\n"
        f"<b>{_sc('User ID')}:</b> <code>{_format_user_id(user)}</code>\n\n"
        f"<b>{_sc('Status')}:</b> {_escape(status)}\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(text)


async def log_approval_mode_change(
    chat, user, status: str, *, source: str = "CHANNEL",
    usernames: Optional[int] = None,
) -> None:
    """An Approval Mode enable/disable/change event for a channel."""

    header = (
        SYM_ON + " <b>" + _sc("Approval Mode Enabled") + "</b>" if status == "ENABLED"
        else SYM_OFF + " <b>" + _sc("Approval Mode Disabled") + "</b>" if status == "DISABLED"
        else SYM_ON + f" <b>{_sc('Approval Mode')} {_escape(status)}</b>"
    )
    count_line = ""
    if usernames is not None:
        count_line = f"<b>{_sc('Approved usernames')}:</b> {int(usernames)}\n\n"
    text = (
        f"{header}\n\n"
        f"<b>{_sc('Source')}:</b> {_escape(source)}\n\n"
        f"<b>{_sc('Channel')}:</b> {await _channel_title(chat)}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{_format_channel_id(chat)}</code>\n"
        f"<b>{_sc('Username')}:</b> {await _channel_username(chat)}\n\n"
        f"<b>{_sc('Changed By')}:</b> {_build_mention(user) if user is not None else 'Channel Admin'}\n"
        f"<b>{_sc('User ID')}:</b> <code>{_format_user_id(user)}</code>\n\n"
        f"{count_line}"
        f"<b>{_sc('Status')}:</b> {_escape(status)}\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(text)


async def log_approval_usernames_changed(
    chat, user, action: str, usernames: list, *, total: int,
) -> None:
    """Allowed usernames were added to / removed from a channel's list."""

    shown = ", ".join(f"@{_escape(u)}" for u in usernames[:10])
    if len(usernames) > 10:
        shown += f" (+{len(usernames) - 10} more)"
    if action == "ADDED":
        header = SYM_ADD + " <b>" + _sc("Approval Mode — Usernames Added") + "</b>"
    elif action == "REMOVED":
        header = SYM_REMOVE + " <b>" + _sc("Approval Mode — Usernames Removed") + "</b>"
    elif action == "CLEARED":
        header = SYM_REMOVE + " <b>" + _sc("Approval Mode — List Cleared") + "</b>"
    else:
        header = f"<b>{_sc('Approval Mode List')} {_escape(action)}</b>"

    text = (
        f"{header}\n\n"
        f"<b>{_sc('Channel')}:</b> {await _channel_title(chat)}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{_format_channel_id(chat)}</code>\n\n"
        f"<b>{_sc('Usernames')}:</b> {shown or '—'}\n"
        f"<b>{_sc('List size')}:</b> {int(total)}\n\n"
        f"<b>{_sc('Changed By')}:</b> {_build_mention(user) if user is not None else 'Channel Admin'}\n"
        f"<b>{_sc('User ID')}:</b> <code>{_format_user_id(user)}</code>\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(text)


async def log_approval_mixed_warning(
    chat, message, allowed: list, unapproved: list,
) -> None:
    """A post carried BOTH approved and unapproved usernames: kept + warned.

    Per the Approval Mode policy the post is NOT deleted in the mixed
    case — this warning goes to the logger group instead.

    The post itself (chat id + message id) is the reliable event-specific
    identifier here: one post yields at most one mixed warning per
    process, while different posts each get their own warning.
    """

    def _names(values: list) -> str:
        shown = ", ".join(f"@{_escape(v)}" for v in values[:8])
        if len(values) > 8:
            shown += f" (+{len(values) - 8} more)"
        return shown or "—"

    text = (
        SYM_WARN + " <b>" + _sc("Approval Mode — Mixed Usernames Warning") + "</b>\n\n"
        f"<b>{_sc('Channel')}:</b> {await _channel_title(chat)}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{_format_channel_id(chat)}</code>\n"
        f"<b>{_sc('Post ID')}:</b> <code>{getattr(message, 'id', '?')}</code>\n\n" +
        SYM_ON + f" <b>{_sc('Approved found')}:</b> {_names(list(allowed))}\n"
        f"<b>{_sc('Unapproved found')}:</b> {_names(list(unapproved))}\n\n"
        f"<b>{_sc('Preview')}:</b> {_message_preview_line(message)}\n\n"
        f"<b>{_sc('Status')}:</b> KEPT ({_sc('contains at least one approved username')})\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(
        text,
        event_id=(
            "approval_mixed", _format_channel_id(chat),
            getattr(message, "id", 0),
        ),
    )


async def log_bannedwords_change(
    chat, user, status: str, *, source: str = "CHANNEL",
    total: Optional[int] = None,
) -> None:
    """A Banned Words enable/disable event for a channel."""

    header = (
        SYM_ON + " <b>" + _sc("Banned Words Enabled") + "</b>" if status == "ENABLED"
        else SYM_OFF + " <b>" + _sc("Banned Words Disabled") + "</b>" if status == "DISABLED"
        else f"<b>{_sc('Banned Words')} {_escape(status)}</b>"
    )
    count_line = ""
    if total is not None:
        count_line = f"<b>{_sc('Banned words')}:</b> {int(total)}\n\n"
    text = (
        f"{header}\n\n"
        f"<b>{_sc('Source')}:</b> {_escape(source)}\n\n"
        f"<b>{_sc('Channel')}:</b> {await _channel_title(chat)}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{_format_channel_id(chat)}</code>\n"
        f"<b>{_sc('Username')}:</b> {await _channel_username(chat)}\n\n"
        f"<b>{_sc('Changed By')}:</b> {_build_mention(user) if user is not None else 'Channel Admin'}\n"
        f"<b>{_sc('User ID')}:</b> <code>{_format_user_id(user)}</code>\n\n"
        f"{count_line}"
        f"<b>{_sc('Status')}:</b> {_escape(status)}\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(text)


async def log_bannedwords_list_changed(
    chat, user, action: str, words: list, *, total: int,
) -> None:
    """Words were added to / removed from a channel's banned-words list."""

    shown = ", ".join(f'"{_escape(w)}"' for w in words[:10])
    if len(words) > 10:
        shown += f" (+{len(words) - 10} more)"
    if action == "ADDED":
        header = SYM_ADD + " <b>" + _sc("Banned Words — Words Added") + "</b>"
    elif action == "REMOVED":
        header = SYM_REMOVE + " <b>" + _sc("Banned Words — Word Removed") + "</b>"
    elif action == "CLEARED":
        header = SYM_REMOVE + " <b>" + _sc("Banned Words — List Cleared") + "</b>"
    else:
        header = f"<b>{_sc('Banned Words List')} {_escape(action)}</b>"

    text = (
        f"{header}\n\n"
        f"<b>{_sc('Channel')}:</b> {await _channel_title(chat)}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{_format_channel_id(chat)}</code>\n\n"
        f"<b>{_sc('Words')}:</b> {shown or '—'}\n"
        f"<b>{_sc('List size')}:</b> {int(total)}\n\n"
        f"<b>{_sc('Changed By')}:</b> {_build_mention(user) if user is not None else 'Channel Admin'}\n"
        f"<b>{_sc('User ID')}:</b> <code>{_format_user_id(user)}</code>\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(text)


_SCHEDULE_HEADERS = {
    "CREATED": SYM_ON + " <b>" + _sc("Scheduled Post Created") + "</b>",
    "EDITED": SYM_CONFIG + " <b>" + _sc("Scheduled Post Edited") + "</b>",
    "RESCHEDULED": SYM_CONFIG + " <b>" + _sc("Scheduled Post Rescheduled") + "</b>",
    "CANCELLED": SYM_OFF + " <b>" + _sc("Scheduled Post Cancelled") + "</b>",
    "DELETED": SYM_REMOVE + " <b>" + _sc("Scheduled Post Deleted") + "</b>",
    "SENT": SYM_ON + " <b>" + _sc("Scheduled Post Sent") + "</b>",
    "FAILED": SYM_OFF + " <b>" + _sc("Scheduled Post Failed") + "</b>",
    "MISSED": SYM_OFF + " <b>" + _sc("Scheduled Post Missed") + "</b>",
    "SKIPPED": SYM_OFF + " <b>" + _sc("Scheduled Post Skipped") + "</b>",
    "PAUSED": SYM_PROGRESS + " <b>" + _sc("Scheduled Post Paused") + "</b>",
    "RESUMED": SYM_ON + " <b>" + _sc("Scheduled Post Resumed") + "</b>",
    "TIME_CHANGED": SYM_CONFIG + " <b>" + _sc("Scheduled Post Time Changed") + "</b>",
}
_SCHEDULE_KINDS = {"once": "One-Time", "daily": "Daily"}


async def log_schedule_change(
    channel_id: int, channel_title: Optional[str], user, action: str, *,
    schedule_id: int, when: Optional[str] = None, details: Optional[str] = None,
    kind: Optional[str] = None, protected: Optional[bool] = None,
) -> None:
    """A /Schedule (scheduled post) event. (Same signature as before.)"""

    header = _SCHEDULE_HEADERS.get(
        action, SYM_SUB + f" <b>{_sc('Scheduled Post')} {_escape(action)}</b>"
    )
    actor = _build_mention(user) if user is not None else "Scheduler"
    stored_title = (
        channel_title.strip()
        if isinstance(channel_title, str) and channel_title.strip()
        else ""
    )
    if stored_title and not _looks_like_bot_title(stored_title):
        # A human-readable stored title that is NOT the bot's identity —
        # shown as-is (no API call, unchanged legacy behaviour).
        title = _escape(stored_title)
    else:
        # Either the caller had only a channel ID (worker/DB paths) or the
        # stored value is the BOT'S OWN IDENTITY (a stale/mis-resolved
        # MongoDB write — runtime-reproduced leak): fetch the REAL channel
        # title via the bot client instead. Never the bot's username; a
        # title that genuinely cannot be fetched shows "Unknown Channel".
        if stored_title:
            _diag("schedule stored title is bot identity — re-resolving",
                  input_id=channel_id, chat_title=stored_title)
        title = await _channel_title(None, chat_id=channel_id)
    text = (
        f"{header}\n\n"
        f"<b>{_sc('Schedule')}:</b> <code>#{int(schedule_id)}</code>\n"
        f"<b>{_sc('Channel')}:</b> {title}\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{int(channel_id)}</code>\n"
        + (f"<b>{_sc('Type')}:</b> {_SCHEDULE_KINDS[kind]}\n" if kind in _SCHEDULE_KINDS else "")
        + (f"<b>{_sc('Post Time')}:</b> {_escape(when)}\n" if when else "")
        + (f"<b>{_sc('Protection')}:</b> {'ON' if protected else 'OFF'}\n" if protected is not None else "")
        + f"\n<b>{_sc('By')}:</b> {actor}\n"
        f"<b>{_sc('User ID')}:</b> <code>{_format_user_id(user)}</code>\n\n"
        + (f"<b>{_sc('Details')}:</b> {_escape(details)}\n\n" if details else "")
        + f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    # Every schedule transition (create, pause, resume, ...) is its own
    # genuine event — a schedule paused again later must be logged again.
    await send_log(text)


async def log_createpost_attempt(user) -> None:
    """A non-authorized user reached the final CreatePost gate (denied)."""

    text = (
        SYM_OFF + " <b>" + _sc("Create Post Access Attempt") + "</b>\n\n"
        f"<b>{_sc('User')}:</b> {_build_mention(user)}\n"
        f"<b>{_sc('ID')}:</b> <code>{int(getattr(user, 'id', 0))}</code>\n"
        f"<b>{_sc('Username')}:</b> {_format_username(user)}\n\n"
        f"<b>{_sc('Action')}:</b>\n"
        + _sc("User attempted to create a post but does not have access to CreatePost.")
        + "\n\n"
        f"<b>{_sc('Status')}:</b> × ACCESS DENIED\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(text)


async def log_createpost_published(user, chat_id: int, kind: str) -> None:
    """A Create Post session published a post into a channel successfully.

    Every publication is its own event — several posts by the same user
    to the same channel are each logged.
    """

    text = (
        "<b>" + _sc("Create Post Published") + "</b>\n\n"
        f"<b>{_sc('By')}:</b> {_build_mention(user)}\n"
        f"<b>{_sc('User ID')}:</b> <code>{_format_user_id(user)}</code>\n"
        f"<b>{_sc('Channel ID')}:</b> <code>{int(chat_id)}</code>\n"
        f"<b>{_sc('Post type')}:</b> {_escape(kind)}\n\n"
        f"<b>{_sc('Status')}:</b> ✓ SENT\n\n"
        f"<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    await send_log(text)


async def log_operation_failed(
    title: str, *, chat_id: Optional[int] = None,
    message_id: Optional[int] = None, detail: str = "",
    event_id: Optional[Tuple] = None,
    event_tag: Optional[str] = None,
) -> Tuple[str, Optional[int]]:
    """A failed operation (archive failure, verification failure, ...).

    Routed through the centralized logger so operators see failures in
    the logger group without each subsystem talking to Telegram itself.

    ``event_id`` is only for callers with a RELIABLE event-specific
    identifier (e.g. the MongoDB event key of the audit record); calls
    without one are always logged.

    ``event_tag`` embeds the caller's persistent ``EK:<tag>`` line in
    the message, so a delivered alert can always be tied back to its
    MongoDB delivery record by EXACT token match.

    Returns ``(outcome, message_id)`` from the transport layer:
    ``OUTCOME_SENT`` with the delivered Telegram message id, or
    ``OUTCOME_FAILED`` / ``OUTCOME_UNCERTAIN`` with None — callers that
    track delivery state in MongoDB use this to mark a record "sent"
    ONLY after Telegram accepted the message.  Never raises.
    """
    text = (
        SYM_OFF + f" <b>{_escape(title)}</b>\n\n"
        + (f"<b>{_sc('Channel ID')}:</b> <code>{int(chat_id)}</code>\n" if chat_id else "")
        + (f"<b>{_sc('Post ID')}:</b> <code>{int(message_id)}</code>\n" if message_id else "")
        + (f"\n<b>{_sc('Detail')}:</b> {_escape(detail)}\n" if detail else "")
        + f"\n<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>"
    )
    if event_tag:
        text = append_event_tag(text, event_tag)
    if event_id is not None and not _claim_event(event_id):
        return OUTCOME_FAILED, None  # same actual event, already delivered
    delivered = False
    try:
        outcome, sent_id = await _send_with_outcome(text)
        delivered = outcome == OUTCOME_SENT
        return outcome, sent_id
    finally:
        if event_id is not None and not delivered:
            _release_event(event_id)


# ---------------------------------------------------------------------------
# Post-deletion log — the unified "🗑️ POST DELETED" event
# ---------------------------------------------------------------------------
#
# deletion_audit.mark_deletion_result() owns the deletion outcome and the
# persistent audit record; it claims the event (one log per post per
# outcome) and then calls send_post_deletion_log() below.  The record
# provides: chat_id, channel_title, message_id, reason, source, details,
# content_text (preview) and media_type — everything the log needs.

def _media_label(message) -> str:
    name = getattr(getattr(message, "media", None), "name", None)
    return name if isinstance(name, str) else "text"


def build_post_deletion_text(record: dict, *, kind: str, detail: str = "") -> str:
    """The screenshot-style deletion log body from an audit record."""

    header = _KIND_HEADERS.get(kind, _KIND_HEADERS["failed"])
    status = _KIND_STATUS.get(kind, "FAILED")

    chat_id = (record or {}).get("chat_id")
    message_id = (record or {}).get("message_id")
    title = (record or {}).get("channel_title")
    if _looks_like_bot_title(title):
        # Defence in depth for direct callers: a persisted title that is
        # actually the bot's identity is never rendered — the async
        # transport (:func:`send_post_deletion_log`) re-resolves the real
        # title by id; this pure formatter falls back to Unknown Channel.
        _diag("deletion text title is bot identity — blanked",
              input_id=chat_id, chat_title=title)
        title = None

    preview = str((record or {}).get("content_text") or "").strip()
    media_type = str((record or {}).get("media_type") or "text")
    if not preview:
        preview = f"[{media_type}]" if media_type and media_type != "text" else "[media post]"

    audit_link = (record or {}).get("original_link")
    audit_msg_id = (record or {}).get("audit_message_id")
    archive_chat = (record or {}).get("audit_channel_id")

    lines = [
        header,
        "",
        # "Unknown Channel" — the record's title was missing AND the
        # fetch from the record's chat_id failed (never the bot's
        # username; the numeric ID is still reported separately below).
        f"<b>{_sc('Channel')}:</b> "
        f"{_escape(title) if title else UNKNOWN_CHANNEL_LABEL}",
        f"<b>{_sc('Channel ID')}:</b> <code>{chat_id}</code>",
        f"<b>{_sc('Post ID')}:</b> <code>{message_id}</code>",
        "",
        f"<b>{_sc('Reason')}:</b> {reason_line(record)}",
        f"<b>{_sc('Feature')}:</b> {_source_label((record or {}).get('source'))}",
        "",
        f"<b>{_sc('Preview')}:</b> {_escape(_short_preview(preview))}",
        "",
        f"<b>{_sc('Status')}:</b> {status}",
    ]
    if detail:
        lines.append(f"<b>{_sc('Detail')}:</b> {_escape(detail)}")
    if audit_msg_id and archive_chat:
        # link built by deletion_audit for the forwarded archive copy
        link = (record or {}).get("archive_link")
        if link:
            lines.append(f'\n<a href="{html.escape(str(link), quote=True)}">{_sc("View archived copy")}</a>')
    elif audit_link:
        lines.append(
            f'\n<a href="{html.escape(str(audit_link), quote=True)}">{_sc("Original post link")}</a>'
        )
    lines.append(f"\n<b>{_sc('Time')}:</b> <code>{_format_timestamp()}</code>")
    return "\n".join(lines)


async def send_post_deletion_log(
    record: dict, *, kind: str, event_key: str, detail: str = "",
) -> Tuple[str, Optional[int]]:
    """Send ONE post-deletion log for ``record`` — transport only.

    Formatting + the Telegram send with an honest, never-raising
    outcome.  All persistent delivery state (the ``pending`` /
    ``sending`` / ``sent`` / ``uncertain`` record, atomic claims and
    recovery) is owned by ``utils/deletion_audit.py`` — MongoDB is the
    source of truth, this function touches no database.

    Returns ``(outcome, message_id)``:

    * ``(OUTCOME_SENT, telegram_message_id)`` — Telegram accepted the
      message (this is the id of the delivered log in the logger group).
    * ``(OUTCOME_FAILED, None)`` — Telegram definitely did NOT deliver
      (RPCError / FloodWait it refused to absorb); the caller may retry.
    * ``(OUTCOME_UNCERTAIN, None)`` — unknown outcome; the message MAY
      have been delivered.  The caller records that honestly and lets
      the startup recovery decide.

    Every delivered message carries the event's persistent ``EK:<tag>``
    line so it can always be tied back to its delivery record.  Never
    raises.

    When the audit record carries no (or an empty) ``channel_title``,
    the real channel title is fetched through the bot client using the
    record's ``chat_id`` — the log shows the actual channel, never the
    bot's username; a title that genuinely cannot be fetched renders as
    ``Unknown Channel``.
    """
    stored_title = str((record or {}).get("channel_title") or "").strip()
    if stored_title and _looks_like_bot_title(stored_title):
        # A persisted audit record can carry a mis-resolved title that is
        # actually the bot's identity (runtime-reproduced leak): blank it
        # FIRST so the bot identity can never reach the rendered text,
        # then re-resolve the real title from the record's chat_id.
        _diag("deletion record title is bot identity — re-resolving",
              input_id=(record or {}).get("chat_id"),
              chat_title=stored_title)
        record = dict(record or {})
        record["channel_title"] = ""
        stored_title = ""
    if not stored_title:
        fetched_title, _fetched_username = await _fetch_chat_info(
            (record or {}).get("chat_id"),
        )
        if fetched_title:
            record = dict(record or {})
            record["channel_title"] = fetched_title
    text = build_post_deletion_text(record, kind=kind, detail=detail)
    text = append_event_tag(text, deletion_log_event_tag(event_key, kind))
    try:
        return await _send_with_outcome(text)
    except Exception as exc:  # absolute backstop — the caller must not crash
        log.warning(
            "Post-deletion log transport failure for %s: %s: %s",
            event_key, type(exc).__name__, exc,
        )
        return OUTCOME_UNCERTAIN, None


# ---------------------------------------------------------------------------
# Delivery state lives in MongoDB — see utils/deletion_audit.py
# ---------------------------------------------------------------------------
#
# This module is transport + formatting only.  Whether a deletion log or
# archive-failure alert still needs to be sent is tracked in the
# ``deletion_log_delivery`` collection (``pending`` / ``sending`` /
# ``sent`` / ``uncertain``), claimed atomically by the workers and
# recovered from MongoDB alone — by the startup sweep AND the periodic
# retry worker (batched, with per-record exponential backoff) — Telegram
# history is never scanned.  The ``EK:<tag>`` line embedded in every
# message keeps each delivered log identifiable as its exact event.

def get_logger(name: str):
    """Back-compat shim: the plain application logger (log.txt / console).

    The old placeholder exposed this; keep it so any stray import keeps
    working. Telegram-side logging must use the helpers above.
    """
    return LOGGER(name)
