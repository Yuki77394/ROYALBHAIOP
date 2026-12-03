#
# Copyright (C) 2021-2022 by Yuki77394@Github, < https://github.com/yuki77394 >.
# This file is part of < https://github.com/Yuki77394/SWAGGYHELPER > project,
# and is released under the "MIT License".
# Please see < https://github.com/Yuki77394/SWAGGYHELPER/blob/main/LICENSE >
# All rights reserved.
#
# Private-chat SETGAP / SETDELAY management wizard
# -----------------------------------------------
#
# This plugin provides the PRIVATE-CHAT interface for managing a channel's
# SETGAP / SETDELAY configuration.  It is the ONLY place from which a
# channel's SETGAP or SETDELAY can be DISABLED.
#
# Architecture distinction:
#
#   CHANNEL (plugins/misc/autodelete.py):
#     /setgap 5m     → ENABLE / UPDATE  (command auto-deleted, response auto-deleted after 120s)
#     /setdelay 10m  → ENABLE / UPDATE  (command auto-deleted, response auto-deleted after 120s)
#     /setgap off    → SILENT IGNORE    (command deleted, no response, no DB change)
#     /setdelay off  → SILENT IGNORE    (command deleted, no response, no DB change)
#
#   PRIVATE BOT CHAT (this file):
#     /setgap   → Channel ID → [ENABLE] [DISABLE] → duration (for ENABLE)
#     /setdelay → Channel ID → [ENABLE] [DISABLE] → duration (for ENABLE)
#
# The private chat supports BOTH enable and disable.  The channel only
# supports enable/update.  This is enforced in backend logic, not just UI.
#
# Permission: open to any authenticated user. Channel-admin verification
# is performed by verify_channel_admin() (utils/permissions.py) when the
# Channel ID is submitted AND when ENABLE/DISABLE is executed. The owner
# bypasses the channel-admin check. SUDOers (other than the owner) still
# need to be an admin of the specific target channel.
#
# Session handling: in-memory per-user sessions (SESSIONS dict), same pattern
# as plugins/misc/createpost.py.  Sessions are cleaned up on cancel,
# success, invalid flow, or any error.  No permanent MongoDB data for
# temporary state (setconfig sessions are short-lived; restart-losing is
# acceptable — unlike createpost which has a longer multi-step flow with
# media references; see createpost.py for that persistence decision).

import asyncio
import re
from contextlib import suppress

from pyrogram import filters
from pyrogram.enums import ButtonStyle, ChatMemberStatus, ChatType
from pyrogram.errors import RPCError
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from SWAGGYMUSIC import app
from SWAGGYMUSIC.logging import LOGGER
from SWAGGYMUSIC.utils.logger import (_format_channel_id,
                                      _format_channel_title,
                                      _format_channel_username,
                                      _format_duration,
                                      log_setdelay_change,
                                      log_setgap_change)
from SWAGGYMUSIC.utils.database import (delete_settings_if_unused,
                                        set_gap_duration, settings_db)
from SWAGGYMUSIC.utils.permissions import verify_channel_admin
from SWAGGYMUSIC.utils.channel_resolution import (
    CHANNEL_INPUT_PROMPT,
    ChannelResolutionError,
    resolve_channel_input,
)
from SWAGGYMUSIC.utils.text_style import (
    BTN_BACK,
    BTN_CANCEL,
    BTN_DISABLE,
    BTN_ENABLE,
    LBL_CHANNEL,
    LBL_CHANNEL_ID,
    LBL_USERNAME,
    SYM_CONFIG,
    SYM_INFO,
    SYM_OFF,
    SYM_ON,
    small_caps,
)

log = LOGGER(__name__)

# Duration parser — same limits as autodelete.py (3s .. 24h)
_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smh])\s*$", re.IGNORECASE)
MIN_SECONDS = 3
MAX_SECONDS = 24 * 60 * 60


SESSIONS = {}
LOCK = asyncio.Lock()
PREFIX = "setconfig"


# This filter only matches messages from users who are inside an active
# /setgap or /setdelay private-chat session.  It prevents this wizard from
# swallowing other commands.
ACTIVE_SESSION = filters.create(
    lambda _, __, message: bool(
        message.from_user
        and message.from_user.id in SESSIONS
        and message.chat.type == ChatType.PRIVATE
    )
)


# ---------------------------------------------------------------------------
# Duration parser (same logic as autodelete._parse_duration)
# ---------------------------------------------------------------------------

def _parse_duration(value: str):
    match = _DURATION_RE.fullmatch(value or "")
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2).lower()
    seconds = amount * {"s": 1, "m": 60, "h": 3600}[unit]
    if seconds < MIN_SECONDS or seconds > MAX_SECONDS:
        return None
    return seconds


INVALID_DURATION_TEXT = (
    SYM_OFF + " <b>" + small_caps("Invalid duration") + ".</b>\n\n"
    + small_caps("Use:") + " <code>30s</code> " + small_caps("or") + " <code>5m</code> " + small_caps("or") + " <code>1h</code>\n"
    + small_caps("Minimum:") + " 3 " + small_caps("seconds") + "\n"
    + small_caps("Maximum:") + " 24 " + small_caps("hours")
)


# ---------------------------------------------------------------------------
# Bot admin verification (same as autodelete._bot_admin_status / _bot_can_delete)
# ---------------------------------------------------------------------------

async def _bot_can_delete(chat_id: int) -> bool:
    try:
        member = await app.get_chat_member(chat_id, app.id)
        if member.status == ChatMemberStatus.OWNER:
            return True
        privileges = member.privileges
        return bool(privileges and privileges.can_delete_messages)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Keyboards
# ---------------------------------------------------------------------------

def _action_menu(feature: str, channel_id: int):
    """ENABLE / DISABLE / CANCEL keyboard for the private-chat wizard."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text=BTN_ENABLE,
                    callback_data=f"{PREFIX}:enable:{feature}:{channel_id}",
                    style=ButtonStyle.SUCCESS,
                ),
                InlineKeyboardButton(
                    text=BTN_DISABLE,
                    callback_data=f"{PREFIX}:disable:{feature}:{channel_id}",
                    style=ButtonStyle.DANGER,
                ),
            ],
            [
                InlineKeyboardButton(
                    text=BTN_BACK,
                    callback_data=f"{PREFIX}:back:channel:{feature}",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text=BTN_CANCEL,
                    callback_data=f"{PREFIX}:cancel:{feature}",
                    style=ButtonStyle.DANGER,
                ),
            ],
        ]
    )


def _cancel_menu(feature: str):
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text=BTN_CANCEL,
                    callback_data=f"{PREFIX}:cancel:{feature}",
                    style=ButtonStyle.DANGER,
                ),
            ],
        ]
    )


def _back_action_menu(feature: str, channel_id: int):
    """A single BACK row — reopens the ENABLE/DISABLE action menu.

    The selected channel is preserved: Back never restarts the wizard
    and never asks for the channel again.
    """
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text=BTN_BACK,
                    callback_data=f"{PREFIX}:back:action:{feature}:{channel_id}",
                    style=ButtonStyle.PRIMARY,
                ),
            ],
        ]
    )


def _back_cancel_menu(feature: str, channel_id: int):
    """BACK (to the action menu) + CANCEL for input screens."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    text=BTN_BACK,
                    callback_data=f"{PREFIX}:back:action:{feature}:{channel_id}",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text=BTN_CANCEL,
                    callback_data=f"{PREFIX}:cancel:{feature}",
                    style=ButtonStyle.DANGER,
                ),
            ],
        ]
    )


async def _render_action_menu(query, feature: str, channel_id: int) -> None:
    """Re-render the ENABLE/DISABLE action menu for ``channel_id``.

    The shared target of every BACK press below the action menu:
    valid wizard state (feature + channel) is preserved.
    """
    session = SESSIONS.get(query.from_user.id)
    if session:
        session["feature"] = feature
        session["channel_id"] = channel_id
        session["step"] = "action"
    chat = None
    with suppress(Exception):
        chat = await app.get_chat(channel_id)
    ch_title = _format_channel_title(chat)
    ch_uname = _format_channel_username(chat)
    await query.message.edit_text(
        "<b>" + LBL_CHANNEL + ":</b> " + ch_title + "\n"
        f"<b>{LBL_CHANNEL_ID}:</b> <code>{channel_id}</code>\n"
        "<b>" + LBL_USERNAME + ":</b> " + ch_uname + "\n\n"
        "<b>" + small_caps("Choose an action") + ":</b>",
        reply_markup=_action_menu(feature, channel_id),
    )


# ---------------------------------------------------------------------------
# /setgap — private chat entry point
# ---------------------------------------------------------------------------

@app.on_message(
    filters.command(["setgap"]) & filters.private
)
async def setgap_private_start(_, message: Message):
    """Private-chat /setgap wizard — ask for the Channel ID.

    Open to any authenticated user. The channel-admin check happens in
    the Channel ID input step (setconfig_input → step=="channel_id")
    via verify_channel_admin(). The owner bypasses that check.
    """
    user_id = message.from_user.id

    async with LOCK:
        SESSIONS[user_id] = {"feature": "setgap", "step": "channel_id"}

    await message.reply_text(
        CHANNEL_INPUT_PROMPT,
        reply_markup=_cancel_menu("setgap"),
    )


# ---------------------------------------------------------------------------
# /setdelay — private chat entry point
# ---------------------------------------------------------------------------

@app.on_message(
    filters.command(["setdelay"]) & filters.private
)
async def setdelay_private_start(_, message: Message):
    """Private-chat /setdelay wizard — ask for the Channel ID.

    Open to any authenticated user. The channel-admin check happens in
    the Channel ID input step (setconfig_input → step=="channel_id")
    via verify_channel_admin(). The owner bypasses that check.
    """
    user_id = message.from_user.id

    async with LOCK:
        SESSIONS[user_id] = {"feature": "setdelay", "step": "channel_id"}

    await message.reply_text(
        CHANNEL_INPUT_PROMPT,
        reply_markup=_cancel_menu("setdelay"),
    )


# ---------------------------------------------------------------------------
# /cancel — explicit cancel for private-chat sessions
# ---------------------------------------------------------------------------

@app.on_message(filters.command(["cancel"]) & filters.private)
async def setconfig_cancel_cmd(_, message: Message):
    """Cancel any active setconfig session for the issuing user.

    Open to any user (no SUDO gate) so a user who started a wizard can
    always cancel their own session via /cancel. Only the user's own
    session is affected — cross-user cancellation is impossible because
    we key on ``message.from_user.id``.
    """
    user_id = message.from_user.id
    if user_id in SESSIONS:
        SESSIONS.pop(user_id, None)
        await message.reply_text(SYM_OFF + " <b>" + small_caps("Configuration cancelled") + ".</b>")
    else:
        await message.reply_text(SYM_OFF + " " + small_caps("No active configuration session."))


# ---------------------------------------------------------------------------
# Callback handler — ENABLE / DISABLE / CANCEL buttons
# ---------------------------------------------------------------------------

@app.on_callback_query(filters.regex(rf"^{PREFIX}:"))
async def setconfig_callbacks(_, query: CallbackQuery):
    if not query.from_user:
        return await query.answer("Not available.", show_alert=True)

    user_id = query.from_user.id
    session = SESSIONS.get(user_id)

    data = query.data or ""

    # ─── CANCEL ───────────────────────────────────────────────────
    if data.startswith(f"{PREFIX}:cancel:"):
        feature = data.rsplit(":", 1)[1]
        SESSIONS.pop(user_id, None)
        await query.answer("Cancelled")
        with suppress(Exception):
            await query.message.edit_text(SYM_OFF + " <b>" + small_caps("Configuration cancelled") + ".</b>")
        return

    # Session must exist for any other callback
    if not session:
        return await query.answer(
            small_caps("This setup has expired. Use") + " /setgap " + small_caps("or") + " /setdelay " + small_caps("again."),
            show_alert=True,
        )

    feature = session.get("feature")

    # ─── BACK — one step back, wizard state preserved ──────────────
    if data.startswith(f"{PREFIX}:back:"):
        parts = data.split(":")
        target = parts[2] if len(parts) >= 3 else ""
        cb_feature = parts[3] if len(parts) >= 4 else ""
        if cb_feature != feature:
            return await query.answer(
                f"This button is for /{feature}. Please use the correct wizard.",
                show_alert=True,
            )
        await query.answer()
        if target == "channel":
            # Back from the action menu → the channel-selection prompt.
            session["step"] = "channel_id"
            with suppress(Exception):
                await query.message.edit_text(
                    CHANNEL_INPUT_PROMPT,
                    reply_markup=_cancel_menu(feature),
                )
        elif target == "action":
            # Back from the duration input / a result screen → the
            # ENABLE/DISABLE menu, same channel.
            if len(parts) < 5:
                return await query.answer("Invalid callback.", show_alert=True)
            try:
                channel_id = int(parts[4])
            except ValueError:
                return await query.answer("Invalid Channel ID.", show_alert=True)
            with suppress(Exception):
                await _render_action_menu(query, feature, channel_id)
        else:
            await query.answer("Invalid option.", show_alert=True)
        return

    # ─── ENABLE ────────────────────────────────────────────────────
    if data.startswith(f"{PREFIX}:enable:"):
        parts = data.split(":")
        if len(parts) < 4:
            return await query.answer("Invalid callback.", show_alert=True)

        cb_feature = parts[2]
        if cb_feature != feature:
            return await query.answer(
                f"This button is for /{feature}. Please use the correct wizard.",
                show_alert=True,
            )

        try:
            channel_id = int(parts[3])
        except ValueError:
            return await query.answer("Invalid Channel ID.", show_alert=True)

        # ─── RE-VERIFY channel-admin permission when the button is pressed ──
        # The menu was shown after a verify_channel_admin() check passed
        # at the channel_id input step, but the user's admin status may
        # have been revoked in the meantime, OR a malicious user may have
        # crafted a callback_data with another channel's ID. Re-check
        # here before allowing ENABLE to proceed.
        ok, reason = await verify_channel_admin(channel_id, user_id)
        if not ok:
            SESSIONS.pop(user_id, None)
            await query.answer(
                "You are not authorized to manage this channel.",
                show_alert=True,
            )
            with suppress(Exception):
                await query.message.edit_text(reason)
            return

        session["channel_id"] = channel_id
        session["step"] = "duration"

        await query.answer(small_caps("Enable selected"))
        with suppress(Exception):
            header = (SYM_ON + " " + small_caps("Setgap Enable") if feature == "setgap"
                      else SYM_ON + " " + small_caps("Setdelay Enable"))
            field = "gap" if feature == "setgap" else "deletion delay"
            await query.message.edit_text(
                f"<b>{header}</b>\n\n"
                + small_caps("Please enter the <b>") + field + small_caps("</b> duration.") + "\n\n"
                "<i>" + small_caps("Examples:") + "\n<code>30s</code>\n<code>5m</code>\n<code>10m</code>\n<code>1h</code></i>",
                reply_markup=_back_cancel_menu(feature, channel_id),
            )
        return

    # ─── DISABLE ───────────────────────────────────────────────────
    if data.startswith(f"{PREFIX}:disable:"):
        parts = data.split(":")
        if len(parts) < 4:
            return await query.answer("Invalid callback.", show_alert=True)

        cb_feature = parts[2]
        if cb_feature != feature:
            return await query.answer(
                f"This button is for /{feature}. Please use the correct wizard.",
                show_alert=True,
            )

        try:
            channel_id = int(parts[3])
        except ValueError:
            return await query.answer("Invalid Channel ID.", show_alert=True)

        # ─── RE-VERIFY channel-admin permission when the button is pressed ──
        # Same reason as ENABLE — the user's admin status may have
        # changed since the menu was shown, or the callback_data may be
        # crafted. Disable is the more destructive action, so the
        # re-check is mandatory.
        ok, reason = await verify_channel_admin(channel_id, user_id)
        if not ok:
            SESSIONS.pop(user_id, None)
            await query.answer(
                "You are not authorized to manage this channel.",
                show_alert=True,
            )
            with suppress(Exception):
                await query.message.edit_text(reason)
            return

        await query.answer(small_caps("Disabling…"))

        # Resolve the chat for logging
        chat = None
        try:
            chat = await app.get_chat(channel_id)
        except Exception:
            pass

        # Perform the disable using the existing database layer
        success = await _do_disable(feature, channel_id)

        if success:
            ch_title = _format_channel_title(chat) if chat else "Not Available"
            ch_id = channel_id
            header = (SYM_OFF + " " + small_caps("Setgap Disabled") if feature == "setgap"
                      else SYM_OFF + " " + small_caps("Setdelay Disabled"))

            with suppress(Exception):
                await query.message.edit_text(
                    f"<b>{header}</b>\n\n"
                    f"<b>{LBL_CHANNEL}:</b> {ch_title}\n"
                    f"<b>{LBL_CHANNEL_ID}:</b> <code>{ch_id}</code>\n\n"
                    + small_caps("SETGAP" if feature == "setgap" else "SETDELAY") + " "
                    + small_caps("has been disabled successfully."),
                    reply_markup=_back_action_menu(feature, channel_id),
                )

            # Activity log — source=PRIVATE CHAT
            with suppress(Exception):
                if feature == "setgap":
                    await log_setgap_change(
                        chat, query.from_user, "DISABLED",
                        source="PRIVATE CHAT",
                    )
                else:
                    await log_setdelay_change(
                        chat, query.from_user, "DISABLED",
                        source="PRIVATE CHAT",
                    )
        else:
            with suppress(Exception):
                await query.message.edit_text(
                    SYM_OFF + " <b>" + small_caps("Failed to disable") + ".</b>\n\n"
                    + small_caps("The configuration may not have been enabled, "
                    "or the channel is inaccessible."),
                )

        # Keep the wizard alive so BACK reopens the action menu.
        session["step"] = "action"
        return

    await query.answer(small_caps("Unknown option."), show_alert=True)


# ---------------------------------------------------------------------------
# Text input handler — Channel ID + Duration
# ---------------------------------------------------------------------------

@app.on_message(
    ACTIVE_SESSION
    & ~filters.service
    & ~filters.command("setgap")
    & ~filters.command("setdelay")
    & ~filters.command("cancel")
)
async def setconfig_input(_, message: Message):
    if not message.from_user:
        return

    user_id = message.from_user.id
    session = SESSIONS.get(user_id)
    if not session:
        return

    step = session.get("step")
    feature = session.get("feature", "")
    raw = (message.text or message.caption or "").strip()

    # ─── Channel input — shared resolver (numeric Channel ID only;
    # links, @usernames and invite links are rejected) ────────────
    if step == "channel_id":
        try:
            channel_id, _resolved_chat = await resolve_channel_input(raw)
        except ChannelResolutionError as exc:
            return await message.reply_text(exc.user_message)

        # ─── Channel-admin verification ─────────────────────────────
        # verify_channel_admin checks:
        #   1. The bot can access the channel.
        #   2. The bot has Delete Messages permission there.
        #   3. The user is an admin or the owner of the channel
        #      (owner bypasses this check).
        # On failure, ``reason`` is a user-facing HTML string that
        # explains what the user must do.
        ok, reason = await verify_channel_admin(channel_id, user_id)
        if not ok:
            # Session is invalid — clear it so the user must start over
            # with a channel they actually administer.
            SESSIONS.pop(user_id, None)
            return await message.reply_text(reason)

        # Re-fetch the chat for display (verify_channel_admin already
        # fetched it internally, but we need the title/username here).
        chat = None
        try:
            chat = await app.get_chat(channel_id)
        except Exception:
            pass

        session["channel_id"] = channel_id
        session["step"] = "action"

        ch_title = _format_channel_title(chat)
        ch_uname = _format_channel_username(chat)

        await message.reply_text(
            "<b>" + LBL_CHANNEL + ":</b> " + ch_title + "\n"
            f"<b>{LBL_CHANNEL_ID}:</b> <code>{channel_id}</code>\n"
            "<b>" + LBL_USERNAME + ":</b> " + ch_uname + "\n\n"
            "<b>" + small_caps("Choose an action") + ":</b>",
            reply_markup=_action_menu(feature, channel_id),
        )
        return

    # ─── Duration input ─────────────────────────────────────────────
    if step == "duration":
        seconds = _parse_duration(raw)
        if seconds is None:
            channel_id = session.get("channel_id")
            markup = (
                _back_cancel_menu(feature, channel_id)
                if channel_id else _cancel_menu(feature)
            )
            return await message.reply_text(
                INVALID_DURATION_TEXT,
                reply_markup=markup,
            )

        channel_id = session.get("channel_id")
        if not channel_id:
            SESSIONS.pop(user_id, None)
            return await message.reply_text(
                SYM_OFF + " " + small_caps("Session expired. Please use /setgap or /setdelay again.")
            )

        # ─── RE-VERIFY channel-admin permission before the actual DB write ──
        # The ENABLE callback already re-verified at button-press time,
        # but the user may have spent a minute typing the duration. Re-check
        # here so we never write settings for a channel the user is no
        # longer authorized to manage. This is the final guard before the
        # _do_enable DB write.
        ok, reason = await verify_channel_admin(channel_id, user_id)
        if not ok:
            SESSIONS.pop(user_id, None)
            return await message.reply_text(reason)

        # Resolve chat for logging
        chat = None
        try:
            chat = await app.get_chat(channel_id)
        except Exception:
            pass

        # Perform the enable/update using the existing database layer
        status = await _do_enable(feature, channel_id, seconds)

        ch_title = _format_channel_title(chat) if chat else "Not Available"
        duration_str = _format_duration(seconds)
        header = (SYM_ON + " " + small_caps("Setgap Enabled") if feature == "setgap"
                  else SYM_ON + " " + small_caps("Setdelay Enabled"))
        field = "Gap" if feature == "setgap" else "Delay"

        if status == "ENABLED":
            with suppress(Exception):
                await message.reply_text(
                    f"<b>{header}</b>\n\n"
                    f"<b>{LBL_CHANNEL}:</b> {ch_title}\n"
                    f"<b>{LBL_CHANNEL_ID}:</b> <code>{channel_id}</code>\n\n"
                    f"<b>{small_caps(field)}:</b> <code>{duration_str}</code>\n\n"
                    + small_caps("SETGAP" if feature == "setgap" else "SETDELAY") + " "
                    + small_caps("has been enabled successfully."),
                    reply_markup=_back_action_menu(feature, channel_id),
                )
            with suppress(Exception):
                if feature == "setgap":
                    await log_setgap_change(
                        chat, message.from_user, "ENABLED",
                        gap_value=duration_str,
                        source="PRIVATE CHAT",
                    )
                else:
                    await log_setdelay_change(
                        chat, message.from_user, "ENABLED",
                        delay_value=duration_str,
                        source="PRIVATE CHAT",
                    )

        elif status == "UPDATED":
            old_val = _get_old_value(channel_id, feature)
            header_upd = (SYM_CONFIG + " " + small_caps("Setgap Updated") if feature == "setgap"
                          else SYM_CONFIG + " " + small_caps("Setdelay Updated"))
            with suppress(Exception):
                await message.reply_text(
                    f"<b>{header_upd}</b>\n\n"
                    f"<b>{LBL_CHANNEL}:</b> {ch_title}\n"
                    f"<b>{LBL_CHANNEL_ID}:</b> <code>{channel_id}</code>\n\n"
                    f"<b>{small_caps('Previous')} {small_caps(field)}:</b> <code>{old_val}</code>\n"
                    f"<b>{small_caps('New')} {small_caps(field)}:</b> <code>{duration_str}</code>\n\n"
                    + small_caps("SETGAP" if feature == "setgap" else "SETDELAY") + " "
                    + small_caps("has been updated successfully."),
                    reply_markup=_back_action_menu(feature, channel_id),
                )
            with suppress(Exception):
                if feature == "setgap":
                    await log_setgap_change(
                        chat, message.from_user, "UPDATED",
                        gap_value=duration_str,
                        old_value=old_val,
                        source="PRIVATE CHAT",
                    )
                else:
                    await log_setdelay_change(
                        chat, message.from_user, "UPDATED",
                        delay_value=duration_str,
                        old_value=old_val,
                        source="PRIVATE CHAT",
                    )

        elif status == "NO_CHANGE":
            # Same value was already configured — no state change, no log.
            with suppress(Exception):
                await message.reply_text(
                    SYM_INFO + " <b>" + small_caps("No change needed") + ".</b>\n\n"
                    f"<b>{LBL_CHANNEL}:</b> {ch_title}\n"
                    f"<b>{LBL_CHANNEL_ID}:</b> <code>{channel_id}</code>\n\n"
                    + small_caps("SETGAP" if feature == "setgap" else "SETDELAY") + " "
                    + small_caps("is already set to")
                    + f" <code>{duration_str}</code>.",
                    reply_markup=_back_action_menu(feature, channel_id),
                )

        else:
            with suppress(Exception):
                await message.reply_text(
                    SYM_OFF + " <b>" + small_caps("Configuration failed") + ".</b>\n\n"
                    + small_caps("Please try again."),
                    reply_markup=_back_action_menu(feature, channel_id),
                )

        # Keep the wizard alive so BACK reopens the action menu for
        # the same channel (Cancel ends it separately).
        session["step"] = "action"
        return


# ---------------------------------------------------------------------------
# Database operations — reuse the existing schema and worker
# ---------------------------------------------------------------------------

async def _do_enable(feature: str, channel_id: int, seconds: int) -> str:
    """Enable or update SETGAP/SETDELAY for a channel.

    Returns "ENABLED", "UPDATED", "NO_CHANGE", or None on failure.
    Reuses the existing mongodb.autodelete_settings collection and schema.
    """
    try:
        if feature == "setgap":
            # Same atomic helper as the channel command: the SAME duration
            # keeps the running timer and accepted-post history; only a
            # first activation or a real duration change starts a fresh
            # gap window.
            status, old_val = await set_gap_duration(channel_id, seconds)
            if status == "UPDATED":
                # Store old value for the caller to use in the log
                _set_old_value(channel_id, feature, _format_duration(old_val))
            return status

        else:  # setdelay
            prior = await settings_db.find_one({"chat_id": channel_id})
            was_enabled = bool(prior and prior.get("enabled"))
            old_val = int(prior.get("delay") or 0) if was_enabled else 0

            await settings_db.update_one(
                {"chat_id": channel_id},
                {
                    "$set": {
                        "chat_id": channel_id,
                        "delay": seconds,
                        "enabled": True,
                    }
                },
                upsert=True,
            )

            if not was_enabled:
                return "ENABLED"
            elif old_val != seconds:
                _tmp = _format_duration(old_val)
                _set_old_value(channel_id, feature, _tmp)
                return "UPDATED"
            else:
                return "NO_CHANGE"  # Same value — no state change

    except Exception as exc:
        log.warning("_do_enable failed: %s: %s", type(exc).__name__, exc)
        return None


# Side-channel for passing old_value from _do_enable to the caller.
# This avoids changing the return type of _do_enable.
_OLD_VALUES = {}

def _set_old_value(channel_id: int, feature: str, old_val: str):
    _OLD_VALUES[(channel_id, feature)] = old_val

def _get_old_value(channel_id: int, feature: str) -> str:
    return _OLD_VALUES.pop((channel_id, feature), "N/A")


async def _do_disable(feature: str, channel_id: int) -> bool:
    """Disable SETGAP/SETDELAY for a channel.

    This is the ONLY code path that can disable these features.
    Channel-side /setgap off and /setdelay off are silently ignored.

    The per-channel settings document also holds the /setanonymous
    setting, so it is removed only when /setgap, /setdelay AND
    /setanonymous are all off (database.delete_settings_if_unused).
    """
    try:
        if feature == "setgap":
            await settings_db.update_one(
                {"chat_id": channel_id},
                {"$unset": {
                    "gap_enabled": "", "gap": "",
                    "last_gap_post_at": "", "last_gap_post_msg_id": "",
                    "gap_history": "",
                }},
            )
        else:  # setdelay
            await settings_db.update_one(
                {"chat_id": channel_id},
                {"$unset": {"enabled": "", "delay": ""}},
            )
        await delete_settings_if_unused(channel_id)
        return True
    except Exception as exc:
        log.warning("_do_disable failed: %s: %s", type(exc).__name__, exc)
        return False
