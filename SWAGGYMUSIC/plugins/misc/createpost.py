"""
SWAGGYMUSIC - Interactive Post Creator

Command: /createpost

Two post types:
1. Hidden Video Preview - manually written text + external MP4 URL.
2. Normal Post - existing Format 1 / Format 2 flow.

Sessions are persisted to MongoDB (mongodb.createpost_sessions) so a
bot restart does NOT lose an in-flight wizard. See
SWAGGYMUSIC/utils/createpost_sessions.py for the persistence layer.
The in-memory SESSIONS dict is kept as a fast-path cache and as a
fallback if the DB is unavailable; the persistent store is the source
of truth.
"""

import asyncio
import random
import re
from contextlib import suppress

from pyrogram import filters, raw
from pyrogram.enums import ButtonStyle, ChatMemberStatus, ChatType
from pyrogram.errors import PeerIdInvalid
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import config
from SWAGGYMUSIC import app
from SWAGGYMUSIC.logging import LOGGER
from SWAGGYMUSIC.utils.logger import (log_createpost_attempt,
                                      log_createpost_published)
from SWAGGYMUSIC.utils.createpost_sessions import (
    delete_session as _db_delete_session,
    load_session as _db_load_session,
    save_session as _db_save_session,
)
from SWAGGYMUSIC.utils.permissions import verify_channel_admin
from SWAGGYMUSIC.utils.channel_resolution import (
    CHANNEL_INPUT_PROMPT,
    ChannelResolutionError,
    resolve_channel_input,
)
from SWAGGYMUSIC.utils.user_resolution import (
    InvalidUserIdInput,
    UserResolutionError,
    ensure_user_peer,
    log_resolution_failure,
    parse_user_id,
    resolve_user,
)

log = LOGGER(__name__)


# In-memory session cache + persistent backing store.
# The persistent store (mongodb.createpost_sessions) is the source of
# truth; the in-memory dict is a fast-path cache. On every read we
# refresh from the DB so a restart-recovered session is picked up.
SESSIONS = {}
LOCK = asyncio.Lock()
PREFIX = "createpost"


# IMPORTANT: This filter only matches messages from users who are actually
# inside an active /createpost session. It prevents this wizard from
# swallowing /play, /ping, /song, etc. for everyone else.
#
# Synchronous variant — used inside filters (which cannot await). Only
# checks the in-memory cache; the DB check is async and cannot run
# inside a filter. The first message after a restart will NOT be
# recognized by this filter; the user must send /createpost again OR
# the bot's first response to their next message will load the session
# from the DB (via _get_session in the input handler). This is an
# acceptable trade-off: the common case (user mid-session, no restart)
# is fully handled by the in-memory cache.
ACTIVE_SESSION = filters.create(
    lambda _, __, message: bool(
        message.from_user and message.from_user.id in SESSIONS
    )
)


def _doc_to_session(doc: dict) -> dict:
    """Convert a createpost_sessions document into the in-memory session dict.

    Only the fields the wizard reads are copied. ``step`` is required;
    all others are optional and default to None.
    """
    return {
        "step": doc.get("step", "post_type"),
        "post_type": doc.get("post_type"),
        "chat_id": doc.get("chat_id"),
        "format": doc.get("format"),
        "target_user_id": doc.get("target_user_id"),
        "target_user_name": doc.get("target_user_name"),
        "position": doc.get("position"),
        "color": doc.get("color"),
        "hidden_text": doc.get("hidden_text"),
        "video_url": doc.get("video_url"),
        "photo_ref": doc.get("photo_ref"),
        # NOTE: hidden_entities is NOT persisted — see createpost_sessions.py
        # docstring. It is only kept in the in-memory session for the
        # current run.
    }


async def _get_session(user_id: int) -> dict:
    """Load the session for ``user_id`` from cache or DB.

    Returns an empty dict if no session exists (the caller should
    check ``not session`` and bail out).
    """
    if user_id in SESSIONS:
        return SESSIONS[user_id]
    doc = await _db_load_session(user_id)
    if doc:
        sess = _doc_to_session(doc)
        SESSIONS[user_id] = sess
        return sess
    return {}


async def _save_session(user_id: int, updates: dict) -> None:
    """Update the in-memory cache AND persist to the DB.

    ``updates`` is a partial dict — only the fields to change. The
    ``step`` field is always persisted so recovery knows where to
    resume.
    """
    sess = SESSIONS.get(user_id, {})
    sess.update(updates)
    SESSIONS[user_id] = sess
    await _db_save_session(user_id, updates)


async def _clear_session(user_id: int) -> None:
    """Remove the session from both the cache and the DB."""
    SESSIONS.pop(user_id, None)
    await _db_delete_session(user_id)


def _back_cancel_menu(target: str):
    """⬅️ BACK (one wizard step back) + ❌ CANCEL — Back never cancels.

    ``target`` is the callback-data token of the step Back returns to;
    the session's saved state (post type, channel, draft …) is kept.
    """
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "⬅️ Bᴀᴄᴋ",
                    callback_data=f"{PREFIX}:back:{target}",
                ),
                InlineKeyboardButton(
                    "❌ Cᴀɴᴄᴇʟ",
                    callback_data=f"{PREFIX}:cancel",
                ),
            ],
        ]
    )


def _post_type_menu():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🎬 Hɪᴅᴅᴇɴ Pʀᴇᴠɪᴇᴡ",
                    callback_data=f"{PREFIX}:type:hidden",
                )
            ],
            [
                InlineKeyboardButton(
                    "🖼 Nᴏʀᴍᴀʟ Pᴏsᴛ",
                    callback_data=f"{PREFIX}:type:normal",
                )
            ],
            [
                InlineKeyboardButton(
                    "❌ Cᴀɴᴄᴇʟ",
                    callback_data=f"{PREFIX}:cancel",
                )
            ],
        ]
    )


def _format_menu():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "📋 Fᴏʀᴍᴀᴛ 1",
                    callback_data=f"{PREFIX}:format:1",
                )
            ],
            [
                InlineKeyboardButton(
                    "📋 Fᴏʀᴍᴀᴛ 2",
                    callback_data=f"{PREFIX}:format:2",
                )
            ],
            [
                InlineKeyboardButton(
                    "⬅️ Bᴀᴄᴋ",
                    callback_data=f"{PREFIX}:back:chat_id",
                ),
                InlineKeyboardButton(
                    "❌ Cᴀɴᴄᴇʟ",
                    callback_data=f"{PREFIX}:cancel",
                )
            ],
        ],
    )


def _preview_position_menu():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "⬆️ Vɪᴅᴇᴏ Aʙᴏᴠᴇ Tᴇxᴛ",
                    callback_data=f"{PREFIX}:position:above",
                )
            ],
            [
                InlineKeyboardButton(
                    "⬇️ Vɪᴅᴇᴏ Bᴇʟᴏᴡ Tᴇxᴛ",
                    callback_data=f"{PREFIX}:position:below",
                )
            ],
            [
                InlineKeyboardButton(
                    "⬅️ Bᴀᴄᴋ",
                    callback_data=f"{PREFIX}:back:chat_id",
                ),
                InlineKeyboardButton(
                    "❌ Cᴀɴᴄᴇʟ",
                    callback_data=f"{PREFIX}:cancel",
                )
            ],
        ]
    )


def _colour_menu():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔵 Bʟᴜᴇ",
                    callback_data=f"{PREFIX}:color:blue",
                ),
                InlineKeyboardButton(
                    "🟢 Gʀᴇᴇɴ",
                    callback_data=f"{PREFIX}:color:green",
                ),
            ],
            [
                InlineKeyboardButton(
                    "🔴 Rᴇᴅ",
                    callback_data=f"{PREFIX}:color:red",
                ),
                InlineKeyboardButton(
                    "⚪ Dᴇғᴀᴜʟᴛ",
                    callback_data=f"{PREFIX}:color:default",
                ),
            ],
            [
                InlineKeyboardButton(
                    "⬅️ Bᴀᴄᴋ",
                    callback_data=f"{PREFIX}:back:user_id",
                ),
                InlineKeyboardButton(
                    "❌ Cᴀɴᴄᴇʟ",
                    callback_data=f"{PREFIX}:cancel",
                )
            ],
        ],
    )


def _button_style(value):
    return {
        "blue": ButtonStyle.PRIMARY,
        "green": ButtonStyle.SUCCESS,
        "red": ButtonStyle.DANGER,
    }.get(value)


def _format_one(mention: str) -> str:
    return (
        f"<b>❖ ʜᴇʏ ᴇᴠᴇʀʏᴏɴᴇ 👋</b>\n\n"
        f"<b>⊚ ɪғ ʏᴏᴜ ɴᴇᴇᴅ ᴀɴʏ ʜᴇʟᴘ • ꜱᴜᴘᴘᴏʀᴛ • ɢᴜɪᴅᴀɴᴄᴇ\n"
        f"ʏᴏᴜ ᴄᴀɴ ᴄᴏɴɴᴇᴄᴛ ᴅɪʀᴇᴄᴛʟʏ 💬✨</b>\n\n"
        f"<b>✦ ᴄᴏᴍᴇ {mention}</b>\n"
        f"<b>✦ ᴀʟᴡᴀʏꜱ ʜᴇʀᴇ ᴛᴏ ʜᴇʟᴘ 🤍</b>\n\n"
        f"<b>•── ⋅ ⋅ ⋅ ───── ⋅ • ⋅ ───── ⋅ ⋅ ⋅ ──•</b>"
    )


def _format_two(mention: str) -> str:
    return (
        f"<b>Uꜱᴇʀɴᴀᴍᴇ Rᴇᴍᴏᴠᴇᴅ 🔄🔄</b>\n\n"
        f"<b>Dᴍ Hᴇʀᴇ : {mention} 💗💗</b>\n\n"
        f"<b>Aᴅᴅ Tᴏ Cᴏɴᴛᴀᴄᴛ Mᴇ Aʟᴡᴀʏꜱ 🚩💚</b>"
    )


def _escape_html_text(text: str) -> str:
    """Escape a user-controlled display name for Telegram HTML.

    Same rules as the final post caption's mention.
    """
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _bot_handle() -> str:
    username = getattr(app, "username", None)
    return f"@{username}" if username else "this bot"


def _invalid_user_id_text(reason: str) -> str:
    """User-facing reply for a typed User ID that fails validation."""
    if reason == InvalidUserIdInput.EMPTY:
        return (
            "❌ <b>No User ID received.</b>\n\n"
            "Send the numeric Telegram User ID, for example:\n"
            "<code>123456789</code>"
        )
    if reason == InvalidUserIdInput.NEGATIVE:
        return (
            "❌ <b>Invalid User ID.</b>\n\n"
            "That looks like a group or channel ID. Send the ID of a Telegram "
            "<b>user</b>, digits only, for example:\n"
            "<code>123456789</code>"
        )
    return (
        "❌ <b>Invalid User ID.</b>\n\n"
        "Send a valid numeric Telegram User ID, digits only, for example:\n"
        "<code>123456789</code>"
    )


def _user_resolution_error_text(exc: UserResolutionError) -> str:
    """User-facing reply when a syntactically valid User ID can't be used."""
    if exc.kind == UserResolutionError.UNRESOLVABLE:
        return (
            "❌ <b>I can't access that user yet.</b>\n\n"
            "Telegram only lets a bot look up a user by ID after the bot has "
            "met them, so this ID can be correct and still fail.\n\n"
            f"<b>Fix:</b> ask that user to open {_bot_handle()} and press "
            "<b>Start</b>, then send the ID again.\n\n"
            "<i>If you typed the ID by hand, double-check it too. Telegram gives "
            "the same answer for IDs that don't exist.</i>"
        )
    if exc.kind == UserResolutionError.DELETED:
        return (
            "❌ <b>That Telegram account has been deleted.</b>\n\n"
            "Send the User ID of an active account."
        )
    if exc.kind == UserResolutionError.RPC_ERROR:
        seconds = exc.flood_wait_seconds
        if seconds:
            return (
                "⏳ <b>Telegram is rate-limiting me right now.</b>\n\n"
                f"Please wait {seconds} seconds, then send the User ID again."
            )
        return (
            "❌ <b>Telegram returned an error while fetching that user.</b>\n\n"
            f"<code>{exc.rpc_id or 'RPC_ERROR'}</code>\n\n"
            "Please try again in a moment."
        )
    return (
        "❌ <b>Failed to fetch the user.</b>\n\n"
        "Something went wrong on my side. Please try again. If it keeps "
        "happening, contact the bot owner."
    )


def _final_send_resolution_error_text(exc: UserResolutionError) -> str:
    """Reply when the target user's peer can't be resolved at the final send."""
    header = "❌ <b>Fᴀɪʟᴇᴅ Tᴏ Cʀᴇᴀᴛᴇ Tʜᴇ Pᴏsᴛ.</b>\n\n"
    if exc.kind == UserResolutionError.UNRESOLVABLE:
        return header + (
            "I can no longer access the selected user, so the mention and the "
            "profile button can't be created. This happens when the bot "
            "restarts while the wizard is open.\n\n"
            f"<b>Fix:</b> ask that user to open {_bot_handle()} and press "
            "<b>Start</b>, then run /createpost again."
        )
    if exc.kind == UserResolutionError.RPC_ERROR:
        seconds = exc.flood_wait_seconds
        if seconds:
            return header + (
                "Telegram is rate-limiting me right now. Please wait "
                f"{seconds} seconds, then run /createpost again."
            )
        return header + (
            "Telegram returned an error while preparing the user mention:\n"
            f"<code>{exc.rpc_id or 'RPC_ERROR'}</code>"
        )
    return header + (
        "Something went wrong while preparing the user mention. Please run "
        "/createpost again."
    )



def _entity_type_name(entity):
    """
    Return a stable lowercase entity type name.

    In Pyrogram/Kurigram, MessageEntity.type can be a MessageEntityType
    value whose value is a raw MessageEntity class (for example
    MessageEntityBold), not the string "bold". The previous implementation
    therefore failed to recognize formatting entities and silently dropped
    them. Handle strings, enum values and raw classes.
    """
    value = getattr(entity, "type", "")

    # Some versions expose a normal string/enum value.
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, str):
        return enum_value.lower()

    if isinstance(value, str):
        return value.lower()

    # Pyrogram/Kurigram commonly exposes the raw MTProto class.
    name = getattr(value, "__name__", "")
    if name:
        name = name.lower()
        if name.startswith("messageentity"):
            name = name[len("messageentity"):]
        return name

    return str(value).lower()


def _shift_entity(entity, shift: int):
    """
    Convert a high-level Pyrogram/Kurigram MessageEntity into its raw
    MTProto equivalent and shift its offset by `shift` UTF-16 code units.
    """
    kind = _entity_type_name(entity)
    offset = int(entity.offset) + shift
    length = int(entity.length)

    mapping = {
        "bold": raw.types.MessageEntityBold,
        "italic": raw.types.MessageEntityItalic,
        "code": raw.types.MessageEntityCode,
        "pre": raw.types.MessageEntityPre,
        "underline": raw.types.MessageEntityUnderline,
        "strikethrough": raw.types.MessageEntityStrike,
        "strike": raw.types.MessageEntityStrike,
        "spoiler": raw.types.MessageEntitySpoiler,
        "blockquote": raw.types.MessageEntityBlockquote,
        "expandable_blockquote": raw.types.MessageEntityBlockquote,
        "text_link": raw.types.MessageEntityTextUrl,
        "text_url": raw.types.MessageEntityTextUrl,
        "url": raw.types.MessageEntityUrl,
        "mention": raw.types.MessageEntityMention,
        "hashtag": raw.types.MessageEntityHashtag,
        "cashtag": raw.types.MessageEntityCashtag,
        "email": raw.types.MessageEntityEmail,
        "phone_number": raw.types.MessageEntityPhone,
    }

    cls = mapping.get(kind)

    if cls is None:
        return None

    if kind == "text_link":
        return cls(offset=offset, length=length, url=entity.url)

    if kind == "pre":
        return cls(
            offset=offset,
            length=length,
            language=getattr(entity, "language", "") or "",
        )

    return cls(offset=offset, length=length)


async def _send_hidden_preview(
    chat_id: int,
    text: str,
    video_url: str,
    entities,
    show_above_text: bool,
):
    """
    Send a hidden-link MP4 preview through Telegram's raw MTProto
    messages.sendMessage API.

    `invert_media=True` places the webpage/video preview above the text.
    """
    hidden_char = "\u200b"

    # Do NOT add blank lines before the visible text. The old implementation
    # used "\u200b\n\n", which created the unwanted empty space in the post.
    final_text = hidden_char + text

    # All original user formatting starts after the one-character hidden URL.
    shift = 1
    raw_entities = []

    # Hidden URL entity at offset 0.
    raw_entities.append(
        raw.types.MessageEntityTextUrl(
            offset=0,
            length=1,
            url=video_url,
        )
    )

    for entity in entities or []:
        converted = _shift_entity(entity, shift)
        if converted is not None:
            raw_entities.append(converted)

    peer = await app.resolve_peer(chat_id)

    return await app.invoke(
        raw.functions.messages.SendMessage(
            peer=peer,
            no_webpage=False,
            invert_media=bool(show_above_text),
            random_id=random.randint(-(2**63), 2**63 - 1),
            message=final_text,
            entities=raw_entities,
        )
    )


async def _bot_admin_status(chat_id: int):
    """Check that the bot can access the target chat and can post."""
    try:
        chat = await app.get_chat(chat_id)
        member = await app.get_chat_member(chat_id, app.id)
    except Exception as exc:
        return (
            False,
            "❌ <b>I can't access that chat.</b>\n\n"
            f"<code>{type(exc).__name__}: {str(exc)[:300]}</code>",
        )

    if member.status not in (
        ChatMemberStatus.OWNER,
        ChatMemberStatus.ADMINISTRATOR,
    ):
        return (
            False,
            "❌ <b>I am not an administrator in that chat.</b>\n\n"
            "Please add/promote the bot as an admin and try again.",
        )

    if chat.type == ChatType.CHANNEL:
        privileges = member.privileges
        if not privileges or not privileges.can_post_messages:
            return (
                False,
                "❌ <b>I am an admin, but I don't have permission "
                "to post messages in this channel.</b>\n\n"
                "Enable <b>Post Messages</b> for the bot and try again.",
            )

    return True, None


# ---------------------------------------------------------------------------
# Channel-admin authorization (final-stage gate, Part 3)
# ---------------------------------------------------------------------------
#
# Pre-Part-3, the final send was gated behind a SUDOERS check — only the
# owner and explicitly-sudoed users could actually create a post, even
# though any user could walk through the wizard. This blocked normal
# channel admins from using /createpost for their own channels.
#
# Post-Part-3, the final send is gated behind verify_channel_admin():
# the requesting user must be an admin (or the owner) of the TARGET
# channel they specified in the wizard. The owner bypasses the check
# (preserving global owner control). SUDOers (other than the owner)
# still need to be an admin of the specific target channel.
#
# The check is performed at the FINAL send step (not at wizard entry)
# so users can walk through the entire wizard and only get stopped if
# they are not an admin of the target channel. The bot's own admin
# status in the target channel is verified separately by
# _bot_admin_status() at the chat_id input step (unchanged from
# pre-Part-3).
#
# The restriction is enforced identically for BOTH final send paths:
#   1. Hidden Preview  →  _send_hidden_preview()  (raw MTProto send)
#   2. Normal Post     →  app.send_photo()        (Bot API send_photo)


RESTRICTION_TEXT = (
    "🔒 <b>Not Authorized</b>\n\n"
    "You must be an <b>administrator</b> of the target channel to create a post there.\n\n"
    "If you believe this is an error, ask the channel owner to promote you as an admin, "
    "or contact the bot owner.\n\n"
    "❌ Yᴏᴜʀ ᴘᴏsᴛ ᴡᴀs ɴᴏᴛ ᴄʀᴇᴀᴛᴇᴅ."
)


def _restriction_keyboard():
    """Single 'Get Access' button that opens the owner's Telegram profile.

    Uses ``user_id=`` (not ``url=``) so Pyrogram renders it as a user-mention
    URL button — tapping it opens the owner's chat directly without firing
    any bot callback. This matches the existing Owner button on the /start
    panel (utils/inline/start.py).
    """
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text="Cᴏɴᴛᴀᴄᴛ Owɴᴇʀ",
                    user_id=config.OWNER_ID,
                    style=ButtonStyle.SUCCESS,
                )
            ]
        ]
    )


async def _send_restriction_message(message: Message):
    """Send the channel-admin restriction message + 'Contact Owner' button.

    The caller is responsible for popping the user's session AFTER this
    returns, so the cleanup ordering matches the spec ('clean up the
    session AFTER showing the restriction message').

    The button is a user-profile button: Kurigram resolves OWNER_ID's peer
    while serializing it, and raises PeerIdInvalid when the bot holds no
    access hash for the owner (the in-memory peer cache is empty after a
    restart). The restriction notice is then sent without the button rather
    than not at all, so the caller's cleanup still runs.
    """
    try:
        await message.reply_text(
            RESTRICTION_TEXT,
            reply_markup=_restriction_keyboard(),
        )
    except PeerIdInvalid as exc:
        log_resolution_failure(
            app,
            "send restriction message (Contact Owner button)",
            config.OWNER_ID,
            exc,
            {"feature": "createpost", "requester_id": getattr(message.from_user, "id", None)},
        )
        await message.reply_text(RESTRICTION_TEXT)


@app.on_message(filters.command("createpost"))
async def createpost_start(_, message: Message):
    if not message.from_user:
        return

    user_id = message.from_user.id

    async with LOCK:
        SESSIONS[user_id] = {"step": "post_type"}
        # Persist the new session so a restart mid-wizard can recover it.
        await _save_session(user_id, {"step": "post_type"})

    await message.reply_text(
        "<b>🛠 Pᴏsᴛ Cʀᴇᴀᴛᴏʀ</b>\n\n"
        "<b>⚠️ Bᴇғᴏʀᴇ ᴜsɪɴɢ ᴛʜɪs ғᴇᴀᴛᴜʀᴇ:</b>\n"
        "Tʜᴇ ʙᴏᴛ ᴍᴜsᴛ ʙᴇ ᴀɴ <b>ᴀᴅᴍɪɴ</b> ɪɴ ʏᴏᴜʀ "
        "ɢʀᴏᴜᴘ/ᴄʜᴀɴɴᴇʟ.\n\n"
        "Cʜᴏᴏsᴇ ᴛʜᴇ ᴛʏᴘᴇ ᴏғ ᴘᴏsᴛ ʏᴏᴜ ᴡᴀɴᴛ ᴛᴏ ᴄʀᴇᴀᴛᴇ:",
        reply_markup=_post_type_menu(),
    )


@app.on_message(filters.command("cancel"))
async def createpost_cancel(_, message: Message):
    """Cancel any active /createpost session for the issuing user.

    Open to any user (no SUDO gate) — a user who started a wizard can
    always cancel their own session. Only the user's own session is
    affected (keyed on ``message.from_user.id``).
    """
    if message.from_user:
        await _clear_session(message.from_user.id)

    await message.reply_text("❌ <b>Pᴏsᴛ Cʀᴇᴀᴛᴏʀ ᴄᴀɴᴄᴇʟʟᴇᴅ.</b>")


@app.on_callback_query(filters.regex(rf"^{PREFIX}:"))
async def createpost_callbacks(_, query: CallbackQuery):
    if not query.from_user:
        return await query.answer("Not available.", show_alert=True)

    user_id = query.from_user.id
    # Load from cache or DB (so a restart-recovered session is recognized).
    session = await _get_session(user_id)

    if not session:
        return await query.answer(
            "This setup has expired. Use /createpost again.",
            show_alert=True,
        )

    data = query.data or ""

    if data == f"{PREFIX}:cancel":
        await _clear_session(user_id)
        await query.answer("Cancelled")
        with suppress(Exception):
            await query.message.edit_text(
                "❌ <b>Pᴏsᴛ Cʀᴇᴀᴛᴏʀ ᴄᴀɴᴄᴇʟʟᴇᴅ.</b>"
            )
        return

    # ─── ⬅️ BACK — one wizard step back, draft state preserved ──────
    if data.startswith(f"{PREFIX}:back:"):
        target = data.rsplit(":", 1)[1]
        step_texts = {
            "post_type": (
                "<b>🛠 Pᴏsᴛ Cʀᴇᴀᴛᴏʀ</b>\n\n"
                "<b>⚠️ Bᴇғᴏʀᴇ ᴜsɪɴɢ ᴛʜɪs ғᴇᴀᴛᴜʀᴇ:</b>\n"
                "Tʜᴇ ʙᴏᴛ ᴍᴜsᴛ ʙᴇ ᴀɴ <b>ᴀᴅᴍɪɴ</b> ɪɴ ʏᴏᴜʀ "
                "ɢʀᴏᴜᴘ/ᴄʜᴀɴɴᴇʟ.\n\n"
                "Cʜᴏᴏsᴇ ᴛʜᴇ ᴛʏᴘᴇ ᴏғ ᴘᴏsᴛ ʏᴏᴜ ᴡᴀɴᴛ ᴛᴏ ᴄʀᴇᴀᴛᴇ:",
                _post_type_menu(),
            ),
            "chat_id": (
                ("<b>🎬 Hɪᴅᴅᴇɴ Pʀᴇᴠɪᴇᴡ</b>\n\n" if session.get("post_type") == "hidden"
                 else "<b>🖼 Nᴏʀᴍᴀʟ Pᴏsᴛ</b>\n\n")
                + CHANNEL_INPUT_PROMPT,
                _back_cancel_menu("type"),
            ),
            "format": (
                "<b>✅ Bᴏᴛ Aᴅᴍɪɴ Vᴇʀɪғɪᴇᴅ.</b>\n\n"
                "<b>1/5 — Cʜᴏᴏsᴇ Pᴏsᴛ Fᴏʀᴍᴀᴛ</b>",
                _format_menu(),
            ),
            "position": (
                "<b>✅ Bᴏᴛ Aᴅᴍɪɴ Vᴇʀɪғɪᴇᴅ.</b>\n\n"
                "<b>1/4 — Cʜᴏᴏsᴇ Vɪᴅᴇᴏ Pᴏsɪᴛɪᴏɴ</b>\n\n"
                "Choose whether the video preview should appear above "
                "or below your text.",
                _preview_position_menu(),
            ),
            "user_id": (
                "<b>2/5 — Sᴇɴᴅ Uꜱᴇʀ ID</b>\n\n"
                "Send the Telegram User ID whose name and mention "
                "should appear in the post.\n\n"
                "<i>Example: 123456789</i>",
                _back_cancel_menu("format"),
            ),
            "hidden_text": (
                "<b>2/4 — Sᴇɴᴅ Pᴏsᴛ Tᴇxᴛ</b>\n\n"
                "Send the complete text/caption you want in the post.",
                _back_cancel_menu("position"),
            ),
            "photo": (
                "<b>4/5 — Sᴇɴᴅ Pʜᴏᴛᴏ</b>\n\n"
                "Send the image as a Telegram photo, or send a direct image URL.",
                _back_cancel_menu("color"),
            ),
        }
        if target not in step_texts:
            return await query.answer("Invalid option.", show_alert=True)
        text, markup = step_texts[target]
        await query.answer()
        # Back NEVER cancels: the draft state stays saved, only the step
        # moves back — and the step change is persisted like every other.
        await _save_session(user_id, {"step": target})
        with suppress(Exception):
            await query.message.edit_text(text, reply_markup=markup)
        return

    if data.startswith(f"{PREFIX}:type:"):
        if session.get("step") != "post_type":
            return await query.answer("Please follow the current step.", show_alert=True)

        selected_type = data.rsplit(":", 1)[1]
        if selected_type not in ("hidden", "normal"):
            return await query.answer("Invalid post type.", show_alert=True)

        await _save_session(user_id, {
            "post_type": selected_type,
            "step": "chat_id",
        })

        await query.answer("Type selected")
        with suppress(Exception):
            if selected_type == "hidden":
                await query.message.edit_text(
                    "<b>🎬 Hɪᴅᴅᴇɴ Pʀᴇᴠɪᴇᴡ</b>\n\n"
                    + CHANNEL_INPUT_PROMPT,
                    reply_markup=_back_cancel_menu("type"),
                )
            else:
                await query.message.edit_text(
                    "<b>🖼 Nᴏʀᴍᴀʟ Pᴏsᴛ</b>\n\n"
                    + CHANNEL_INPUT_PROMPT,
                    reply_markup=_back_cancel_menu("type"),
                )
        return

    if data.startswith(f"{PREFIX}:format:"):
        if session.get("step") != "format":
            return await query.answer("Please follow the current step.", show_alert=True)

        selected_format = data.rsplit(":", 1)[1]
        if selected_format not in ("1", "2"):
            return await query.answer("Invalid format.", show_alert=True)

        await _save_session(user_id, {
            "format": selected_format,
            "step": "user_id",
        })
        await query.answer("Format selected")
        with suppress(Exception):
            await query.message.edit_text(
                "<b>2/5 — Sᴇɴᴅ Uꜱᴇʀ ID</b>\n\n"
                "Send the Telegram User ID whose name and mention "
                "should appear in the post.\n\n"
                "<i>Example: 123456789</i>",
                reply_markup=_back_cancel_menu("format"),
            )
        return

    if data.startswith(f"{PREFIX}:position:"):
        if session.get("post_type") != "hidden":
            return await query.answer(
                "This option is only for Hidden Preview.",
                show_alert=True,
            )

        if session.get("step") != "position":
            return await query.answer(
                "Please follow the current step.",
                show_alert=True,
            )

        position = data.rsplit(":", 1)[1]

        if position not in ("above", "below"):
            return await query.answer(
                "Invalid position.",
                show_alert=True,
            )

        await _save_session(user_id, {
            "position": position,
            "step": "hidden_text",
        })

        await query.answer("Position selected")

        with suppress(Exception):
            await query.message.edit_text(
                "<b>2/4 — Sᴇɴᴅ Pᴏsᴛ Tᴇxᴛ</b>\n\n"
                "Send the complete text/caption you want in the post.",
                reply_markup=_back_cancel_menu("position"),
            )

        return

    if data.startswith(f"{PREFIX}:color:"):
        if session.get("step") != "color":
            return await query.answer("Please follow the current step.", show_alert=True)

        selected_color = data.rsplit(":", 1)[1]
        if selected_color not in ("blue", "green", "red", "default"):
            return await query.answer("Invalid colour.", show_alert=True)

        await _save_session(user_id, {
            "color": selected_color,
            "step": "photo",
        })
        await query.answer("Colour selected")
        with suppress(Exception):
            await query.message.edit_text(
                "<b>4/5 — Sᴇɴᴅ Pʜᴏᴛᴏ</b>\n\n"
                "Send the image as a Telegram photo, or send a direct image URL.",
                reply_markup=_back_cancel_menu("color"),
            )
        return

    await query.answer("Unknown option.", show_alert=True)


@app.on_message(ACTIVE_SESSION & ~filters.service & ~filters.command("createpost") & ~filters.command("cancel"))
async def createpost_input(_, message: Message):
    if not message.from_user:
        return

    user_id = message.from_user.id
    # Load from cache or DB (so a restart-recovered session is recognized).
    # If the in-memory cache was empty (e.g. right after a restart) but
    # the DB has a session, _get_session populates the cache and returns
    # it. If neither has a session, return silently.
    session = await _get_session(user_id)
    if not session:
        return

    step = session.get("step")
    raw = (message.text or message.caption or "").strip()

    # Target channel — shared resolver: numeric ID, @username, public
    # t.me link, private/approval invite link (common for both types).
    if step == "chat_id":
        try:
            chat_id, _resolved_chat = await resolve_channel_input(raw)
        except ChannelResolutionError as exc:
            return await message.reply_text(exc.user_message)

        ok, reason = await _bot_admin_status(chat_id)
        if not ok:
            return await message.reply_text(reason)

        await _save_session(user_id, {"chat_id": chat_id})

        if session.get("post_type") == "hidden":
            await _save_session(user_id, {"step": "position"})
            return await message.reply_text(
                "<b>✅ Bᴏᴛ Aᴅᴍɪɴ Vᴇʀɪғɪᴇᴅ.</b>\n\n"
                "<b>1/4 — Cʜᴏᴏsᴇ Vɪᴅᴇᴏ Pᴏsɪᴛɪᴏɴ</b>\n\n"
                "Choose whether the video preview should appear above "
                "or below your text.",
                reply_markup=_preview_position_menu(),
            )

        await _save_session(user_id, {"step": "format"})
        return await message.reply_text(
            "<b>✅ Bᴏᴛ Aᴅᴍɪɴ Vᴇʀɪғɪᴇᴅ.</b>\n\n"
            "<b>1/5 — Cʜᴏᴏsᴇ Pᴏsᴛ Fᴏʀᴍᴀᴛ</b>",
            reply_markup=_format_menu(),
        )

    # Hidden Preview: manually supplied visible text.
    if step == "hidden_text":
        if not raw:
            return await message.reply_text(
                "❌ <b>No text received.</b>\n\nSend the text you want in the post."
            )

        if len(raw) > 4090:
            return await message.reply_text(
                "❌ <b>Text is too long.</b>\n\nPlease keep it under 4090 characters."
            )

        # hidden_entities is kept ONLY in the in-memory cache (not
        # persisted — see createpost_sessions.py docstring). On a
        # restart mid-wizard the user's bold/italic is lost but the
        # text itself is preserved.
        session["hidden_text"] = raw
        session["hidden_entities"] = list(message.entities or [])
        await _save_session(user_id, {
            "hidden_text": raw,
            "step": "hidden_video",
        })

        return await message.reply_text(
            "<b>3/4 — Sᴇɴᴅ Dɪʀᴇᴄᴛ Vɪᴅᴇᴏ URL</b>\n\n"
            "Send a direct <b>.mp4</b> URL.\n\n"
            "<i>Example: https://files.catbox.moe/6ourwe.mp4</i>",
            reply_markup=_back_cancel_menu("hidden_text"),
        )

    # Hidden Preview: external video URL.
    if step == "hidden_video":
        video_url = raw

        if not re.match(r"^https?://\S+$", video_url, re.IGNORECASE):
            return await message.reply_text(
                "❌ <b>Invalid URL.</b>\n\n"
                "Send a direct HTTP/HTTPS video URL, preferably ending in <code>.mp4</code>."
            )

        if not re.search(r"\.mp4(?:$|[?#])", video_url, re.IGNORECASE):
            return await message.reply_text(
                "❌ <b>This doesn't look like a direct MP4 URL.</b>\n\n"
                "Please send a direct <code>.mp4</code> link."
            )

        await _save_session(user_id, {
            "video_url": video_url,
            "step": "hidden_sending",
        })

        # ─── Channel-admin gate (final stage, Part 3) ────────────────
        # The user has completed every wizard step (post type, chat id,
        # position, text, video URL). The very next operation is the
        # actual final send via _send_hidden_preview(). The requesting
        # user MUST be an admin (or the owner) of the target channel.
        # The owner bypasses the check (preserving global owner control).
        target_chat_id = session.get("chat_id")
        ok, reason = await verify_channel_admin(
            target_chat_id, user_id, require_post=True,
        )
        if not ok:
            await _send_restriction_message(message)
            await log_createpost_attempt(message.from_user)
            await _clear_session(user_id)
            return

        await message.reply_text("⏳ <b>Cʀᴇᴀᴛɪɴɢ Hɪᴅᴅᴇɴ Pʀᴇᴠɪᴇᴡ...</b>")

        try:
            visible_text = session["hidden_text"]
            original_entities = session.get("hidden_entities", [])

            await _send_hidden_preview(
                chat_id=session["chat_id"],
                text=visible_text,
                video_url=video_url,
                entities=original_entities,
                show_above_text=(session.get("position") == "above"),
            )

            await message.reply_text(
                "✅ <b>Hɪᴅᴅᴇɴ Pʀᴇᴠɪᴇᴡ Pᴏsᴛ Cʀᴇᴀᴛᴇᴅ.</b>"
            )
            # Centralized logger — Create Post activity.
            with suppress(Exception):
                await log_createpost_published(
                    message.from_user, int(session["chat_id"]), "Hidden Preview",
                )

        except Exception as exc:
            await message.reply_text(
                "❌ <b>Fᴀɪʟᴇᴅ Tᴏ Cʀᴇᴀᴛᴇ Hɪᴅᴅᴇɴ Pʀᴇᴠɪᴇᴡ.</b>\n\n"
                f"<code>{type(exc).__name__}: {str(exc)[:700]}</code>"
            )

        finally:
            await _clear_session(user_id)

        return

    # Normal Post: User ID.
    if step == "user_id":
        try:
            target_user_id = parse_user_id(raw)
        except InvalidUserIdInput as exc:
            return await message.reply_text(_invalid_user_id_text(exc.reason))

        # A bare ID only works if Telegram gives this bot the user's access
        # hash: from the local peer cache, the zero-access-hash lookup, or the
        # destination chat's admin list. See utils/user_resolution.py.
        try:
            target_user = await resolve_user(
                app,
                target_user_id,
                chat_id=session.get("chat_id"),
                context={
                    "feature": "createpost",
                    "step": "user_id",
                    "requester_id": user_id,
                },
            )
        except UserResolutionError as exc:
            return await message.reply_text(_user_resolution_error_text(exc))

        # Persist the target user ID + cached name (NOT the full User
        # object — see createpost_sessions.py docstring). The in-memory
        # cache keeps the full object for the current run.
        session["user"] = target_user
        name = target_user.first_name or "User"
        await _save_session(user_id, {
            "target_user_id": target_user.id,
            "target_user_name": name,
            "step": "color",
        })

        await message.reply_text(
            f"<b>✅ User:</b> <a href='tg://user?id={target_user.id}'>{_escape_html_text(name)}</a>\n\n"
            "<b>3/5 — Cʜᴏᴏsᴇ Bᴜᴛᴛᴏɴ Cᴏʟᴏᴜʀ</b>",
            reply_markup=_colour_menu(),
        )
        return

    # Normal Post: Photo.
    if step == "photo":
        photo = None
        if message.photo:
            photo = message.photo.file_id
        elif raw:
            if not re.match(r"^https?://\S+$", raw, re.IGNORECASE):
                return await message.reply_text(
                    "❌ <b>Invalid image URL.</b>\n\n"
                    "Send a direct image URL or upload the image as a Telegram photo."
                )
            photo = raw

        if not photo:
            return await message.reply_text(
                "❌ <b>No photo received.</b>\n\n"
                "Please send a photo or direct image URL."
            )

        await _save_session(user_id, {
            "photo_ref": photo,
            "step": "sending",
        })
        # Keep the in-memory 'photo' key for backward-compat with the
        # send path below.
        session["photo"] = photo

        # ─── Channel-admin gate (final stage, Part 3) ────────────────
        # Same gate as the hidden-post path. The requesting user MUST
        # be an admin (or the owner) of the target channel.
        target_chat_id = session.get("chat_id")
        ok, reason = await verify_channel_admin(
            target_chat_id, user_id, require_post=True,
        )
        if not ok:
            await _send_restriction_message(message)
            await log_createpost_attempt(message.from_user)
            await _clear_session(user_id)
            return

        await message.reply_text("⏳ <b>Cʀᴇᴀᴛɪɴɢ Yᴏᴜʀ Pᴏsᴛ...</b>")

        try:
            # Recover the target user: prefer the in-memory User object
            # (which has full attributes); fall back to the persisted
            # ID + cached name if the in-memory object was lost (restart
            # mid-wizard). We reconstruct a minimal stand-in object.
            target_user = session.get("user")
            if target_user is None:
                target_user_id_db = session.get("target_user_id")
                target_user_name_db = session.get("target_user_name") or "User"
                if not target_user_id_db:
                    raise RuntimeError(
                        "Session recovery failed: no target user ID. "
                        "Please restart the wizard with /createpost."
                    )
                # Build a lightweight stand-in with the attributes the
                # send path uses (.id, .first_name).
                class _UserStandIn:
                    pass
                target_user = _UserStandIn()
                target_user.id = int(target_user_id_db)
                target_user.first_name = target_user_name_db

            # The caption mention and the profile button below both make
            # Kurigram resolve the user's peer while serializing the send.
            # After a restart mid-wizard the in-memory peer cache is empty,
            # so make sure the peer resolves (or fail with a clear message)
            # instead of losing the mention or the whole send.
            await ensure_user_peer(
                app,
                int(target_user.id),
                chat_id=session.get("chat_id"),
                context={
                    "feature": "createpost",
                    "step": "sending",
                    "requester_id": user_id,
                },
            )

            name = target_user.first_name or "User"

            safe_name = (
                name.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace('"', "&quot;")
            )

            mention = f'<a href="tg://user?id={target_user.id}">{safe_name}</a>'

            caption = (
                _format_one(mention)
                if session["format"] == "1"
                else _format_two(mention)
            )

            style = _button_style(session.get("color"))
            button_kwargs = {"text": name, "user_id": target_user.id}
            if style is not None:
                button_kwargs["style"] = style

            keyboard = InlineKeyboardMarkup(
                [[InlineKeyboardButton(**button_kwargs)]]
            )

            await app.send_photo(
                chat_id=session["chat_id"],
                photo=session["photo"],
                caption=caption,
                reply_markup=keyboard,
            )

            await message.reply_text(
                "✅ <b>Pᴏsᴛ Cʀᴇᴀᴛᴇᴅ Sᴜᴄᴄᴇssғᴜʟʟʏ.</b>"
            )
            # Centralized logger — Create Post activity.
            with suppress(Exception):
                await log_createpost_published(
                    message.from_user, int(session["chat_id"]), "Normal Post",
                )

        except UserResolutionError as exc:
            await message.reply_text(_final_send_resolution_error_text(exc))

        except Exception as exc:
            await message.reply_text(
                "❌ <b>Fᴀɪʟᴇᴅ Tᴏ Cʀᴇᴀᴛᴇ Tʜᴇ Pᴏsᴛ.</b>\n\n"
                f"<code>{type(exc).__name__}: {str(exc)[:700]}</code>"
            )

        finally:
            await _clear_session(user_id)

        return
