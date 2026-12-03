"""Regression tests for the 8-issue hardening fixes.

Covers the fixes that are not already owned by the per-feature files:

* issue 1 — the channel input now takes ONLY the numeric Channel ID
  (detailed parse/reject matrix lives in tests/test_channel_resolution.py);
* issue 2 / 6 — ⬅️ BACK buttons across the wizards: every back target
  re-renders the previous menu, PRESERVES the selected channel and the
  valid wizard state, never cancels, never loops, and every callback
  payload stays within Telegram's 64-byte limit;
* issue 3 — timezone-aware Asia/Kolkata display timestamps (UTC stored,
  IST displayed, correct midnight date rollover);
* issue 4 — the MIXED USERNAMES WARNING carries the same post preview
  as the deletion logs (text/caption, media fallback, safe truncation,
  HTML escaping) and never changes the keep decision;
* issue 5 — logger "Channel:" never substitutes the bot's username;
* issue 8 — the shared small-caps helper styles ONLY static logger
  text; dynamic values stay normal and entities stay intact.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import SWAGGYMUSIC.plugins.misc.approvalmode as am
import SWAGGYMUSIC.plugins.misc.bannedwords as bw
import SWAGGYMUSIC.plugins.misc.createpost as cp
import SWAGGYMUSIC.plugins.bot.setconfig as sc
from SWAGGYMUSIC.utils import logger as logger_mod
from SWAGGYMUSIC.utils.text_style import small_caps, SMALL_CAPS_TABLE

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Issue 1 — the channel input form (all features share it)
# ---------------------------------------------------------------------------

class TestChannelInputForms:
    def test_numeric_channel_id_is_the_only_accepted_form(self):
        from SWAGGYMUSIC.utils.channel_resolution import parse_channel_input
        assert parse_channel_input("-100123456789") == ("id", -100123456789)
        assert parse_channel_input("-1001234567890") == ("id", -1001234567890)

    @pytest.mark.parametrize("raw", [
        "https://t.me/+AbCdEf-123_X",       # private invite link
        "t.me/+AbCdEf",
        "https://t.me/joinchat/AbCdEf",     # legacy invite form
        "telegram.me/joinchat/AbCdEf",
        "+AbCdEf",
        "https://t.me/mychannel",           # public link
        "@mychannel",                       # username
    ])
    def test_link_and_username_forms_are_rejected(self, raw):
        from SWAGGYMUSIC.utils.channel_resolution import (
            ChannelResolutionError,
            parse_channel_input,
        )
        with pytest.raises(ChannelResolutionError) as exc:
            parse_channel_input(raw)
        assert exc.value.code == "invalid_input"
        assert small_caps("Invalid Channel ID") in exc.value.user_message


# ---------------------------------------------------------------------------
# Issue 2 / 6 — Back navigation everywhere
# ---------------------------------------------------------------------------

def _button_data(markup) -> list:
    return [b.callback_data for row in markup.inline_keyboard for b in row]


class TestApprovalModeBack:
    async def test_menu_has_back_and_cancel(self):
        markup = am._menu(-1001234567801)
        buttons = _button_data(markup)
        assert "approvalmode:back:-1001234567801" in buttons
        assert "approvalmode:cancel" in buttons
        assert all(len(d.encode()) <= 64 for d in buttons)

    async def test_back_returns_to_status_menu_and_keeps_session(
        self, mock_db, monkeypatch,
    ):
        from SWAGGYMUSIC import app
        from conftest import make_callback_query

        cid = -1001234567802
        am.SESSIONS[42] = {"step": "add_names", "channel_id": cid}
        app.get_chat = AsyncMock(return_value=SimpleNamespace(id=cid, title="Chan"))
        member = MagicMock()
        member.status = __import__("pyrogram").enums.ChatMemberStatus.ADMINISTRATOR
        member.privileges.can_delete_messages = True
        app.get_chat_member = AsyncMock(return_value=member)

        query = make_callback_query(user_id=42, data=f"approvalmode:back:{cid}")
        await am.approvalmode_callback(app, query)

        query.answer.assert_awaited()               # no error alert
        query.message.edit_text.assert_awaited_once()
        text = query.message.edit_text.await_args.args[0]
        assert "Chan" in text and str(cid) in text
        markup = query.message.edit_text.await_args.kwargs.get("reply_markup")
        assert "approvalmode:enable:{0}".format(cid) in _button_data(markup)
        # Back PRESERVES the session + channel — it does not cancel
        assert am.SESSIONS.get(42) == {"step": "action", "channel_id": cid}

    async def test_back_is_not_cancel(self, mock_db):
        """Cancel ends the wizard; Back keeps it alive."""
        from conftest import make_callback_query

        cid = -1001234567803
        am.SESSIONS[43] = {"step": "action", "channel_id": cid}
        query = make_callback_query(user_id=43, data="approvalmode:cancel")
        from SWAGGYMUSIC import app as _app
        await am.approvalmode_callback(_app, query)
        assert 43 not in am.SESSIONS                # cancel clears

        am.SESSIONS[43] = {"step": "action", "channel_id": cid}
        member = MagicMock()
        member.status = __import__("pyrogram").enums.ChatMemberStatus.ADMINISTRATOR
        member.privileges.can_delete_messages = True
        _app.get_chat_member = AsyncMock(return_value=member)
        _app.get_chat = AsyncMock(return_value=SimpleNamespace(id=cid, title="C"))
        query2 = make_callback_query(user_id=43, data=f"approvalmode:back:{cid}")
        await am.approvalmode_callback(_app, query2)
        assert am.SESSIONS.get(43) == {"step": "action", "channel_id": cid}

    async def test_add_and_remove_screens_offer_back(self):
        add_markup = am._back_cancel_menu(-1001234567804)
        buttons = _button_data(add_markup)
        assert "approvalmode:back:-1001234567804" in buttons
        assert "approvalmode:cancel" in buttons


class TestBannedWordsBack:
    async def test_menu_has_back(self):
        markup = bw._menu(-1001234567805)
        buttons = _button_data(markup)
        assert "bannedwords:back:-1001234567805" in buttons
        assert "bannedwords:cancel" in buttons

    async def test_back_keeps_session(self, mock_db):
        from SWAGGYMUSIC import app
        from conftest import make_callback_query

        cid = -1001234567806
        bw.SESSIONS[44] = {"step": "add_words", "channel_id": cid}
        member = MagicMock()
        member.status = __import__("pyrogram").enums.ChatMemberStatus.ADMINISTRATOR
        member.privileges.can_delete_messages = True
        app.get_chat_member = AsyncMock(return_value=member)
        app.get_chat = AsyncMock(return_value=SimpleNamespace(id=cid, title="BW"))

        query = make_callback_query(user_id=44, data=f"bannedwords:back:{cid}")
        await bw.bannedwords_callback(app, query)
        query.message.edit_text.assert_awaited_once()
        assert bw.SESSIONS.get(44) == {"step": "action", "channel_id": cid}


class TestSetConfigBack:
    async def test_action_menu_has_back(self):
        markup = sc._action_menu("setgap", -1001234567807)
        buttons = _button_data(markup)
        assert "setconfig:back:channel:setgap" in buttons
        assert "setconfig:cancel:setgap" in buttons

    async def test_back_action_reopens_menu_same_channel(self, mock_db):
        from SWAGGYMUSIC import app
        from conftest import make_callback_query

        cid = -1001234567808
        sc.SESSIONS[45] = {"feature": "setdelay", "step": "duration",
                           "channel_id": cid}
        app.get_chat = AsyncMock(return_value=SimpleNamespace(
            id=cid, title="SC", username=None,
        ))
        query = make_callback_query(
            user_id=45, data=f"setconfig:back:action:setdelay:{cid}",
        )
        await sc.setconfig_callbacks(app, query)
        query.message.edit_text.assert_awaited_once()
        markup = query.message.edit_text.await_args.kwargs.get("reply_markup")
        data = _button_data(markup)
        assert f"setconfig:enable:setdelay:{cid}" in data
        assert f"setconfig:disable:setdelay:{cid}" in data
        # channel + feature preserved — the wizard did not restart
        assert sc.SESSIONS.get(45) == {"feature": "setdelay", "step": "action",
                                       "channel_id": cid}

    async def test_duration_input_offers_back(self):
        markup = sc._back_cancel_menu("setgap", -1001234567809)
        buttons = _button_data(markup)
        assert "setconfig:back:action:setgap:-1001234567809" in buttons
        assert "setconfig:cancel:setgap" in buttons


class TestCreatePostBack:
    async def test_menus_offer_back(self):
        # root menu: no Back (nothing before it), the rest go one step up
        assert not any(":back:" in d for d in _button_data(cp._post_type_menu()))
        assert any(":back:chat_id" in d for d in _button_data(cp._format_menu()))
        assert any(":back:chat_id" in d
                   for d in _button_data(cp._preview_position_menu()))
        assert any(":back:user_id" in d for d in _button_data(cp._colour_menu()))

    async def test_back_returns_one_step_and_keeps_draft(self, mock_db):
        """Back from the user-id step to the format menu must NOT lose
        the chosen post type / channel / user — the draft state stays."""
        from SWAGGYMUSIC import app
        from conftest import make_callback_query

        uid = 46
        cp.SESSIONS[uid] = {"step": "user_id", "post_type": "normal",
                            "chat_id": -1001234567810}
        cp.SESSIONS[uid]["target_user_id"] = 777

        async def _save(u, updates):
            cp.SESSIONS[u].update(updates)

        monkey = pytest.MonkeyPatch()
        monkey.setattr(cp, "_save_session", _save)

        query = make_callback_query(user_id=uid, data="createpost:back:format")
        await cp.createpost_callbacks(app, query)
        query.answer.assert_awaited()
        query.message.edit_text.assert_awaited()
        markup = query.message.edit_text.await_args.kwargs.get("reply_markup")
        assert any(":format:1" in d or ":format:2" in d
                   for d in _button_data(markup))
        sess = cp.SESSIONS.get(uid) or {}
        assert sess.get("step") == "format"
        assert sess.get("post_type") == "normal"     # draft preserved
        assert sess.get("chat_id") == -1001234567810
        monkey.undo()

    async def test_back_is_not_cancel_createpost(self, mock_db):
        from SWAGGYMUSIC import app
        from conftest import make_callback_query

        uid = 47
        cp.SESSIONS[uid] = {"step": "user_id", "post_type": "normal"}
        query = make_callback_query(user_id=uid, data="createpost:cancel")
        await cp.createpost_callbacks(app, query)
        assert uid not in cp.SESSIONS                # cancel clears


# ---------------------------------------------------------------------------
# Issue 3 — Asia/Kolkata display timestamps (UTC storage unchanged)
# ---------------------------------------------------------------------------

class TestISTTimestamps:
    def test_known_instant_converts(self):
        # 10:00 UTC == 15:30 IST
        utc = datetime(2026, 3, 15, 10, 0, 0, tzinfo=timezone.utc)
        assert logger_mod.format_ist_timestamp(utc) == "2026-03-15 15:30:00 IST"

    def test_midnight_date_rollover(self):
        # 18:30 UTC == 00:00 IST NEXT day — the date must roll over
        utc = datetime(2026, 12, 31, 18, 30, 0, tzinfo=timezone.utc)
        assert logger_mod.format_ist_timestamp(utc) == "2027-01-01 00:00:00 IST"

    def test_naive_input_is_treated_as_utc(self):
        naive = datetime(2026, 6, 1, 3, 0, 0)      # naive = stored UTC
        assert logger_mod.format_ist_timestamp(naive) == "2026-06-01 08:30:00 IST"

    def test_epoch_seconds_accepted(self):
        ts = int(datetime(2026, 6, 1, 3, 0, 0, tzinfo=timezone.utc).timestamp())
        assert logger_mod.format_ist_timestamp(ts) == "2026-06-01 08:30:00 IST"

    def test_no_utc_label_anywhere(self):
        utc = datetime(2026, 3, 15, 10, 0, 0, tzinfo=timezone.utc)
        assert "UTC" not in logger_mod.format_ist_timestamp(utc)

    async def test_event_log_carries_ist_time(self, monkeypatch):
        import config
        from SWAGGYMUSIC import app

        monkeypatch.setattr(config, "LOGGER_ID", -1005550010, raising=False)
        sent = AsyncMock(return_value=SimpleNamespace(id=1))
        monkeypatch.setattr(app, "send_message", sent)
        chat = SimpleNamespace(id=-1001234567811, title="Ch", username=None)
        await logger_mod.log_setdelay_change(chat, None, "ENABLED", delay_value="5m")
        text = sent.await_args.kwargs.get("text") or sent.await_args.args[-1]
        assert "IST</code>" in text and " UTC" not in text


# ---------------------------------------------------------------------------
# Issue 4 — mixed-usernames warning preview (same shape as deletion logs)
# ---------------------------------------------------------------------------

def _mixed_message(text=None, *, caption=None, media_name=None, chat_id=-1001234567812):
    chat = SimpleNamespace(id=chat_id, title="Chan", username=None)
    msg = SimpleNamespace(id=55, text=text, caption=caption, entities=[],
                          caption_entities=[])
    if media_name:
        msg.media = SimpleNamespace(name=media_name)
    else:
        msg.media = None
    return chat, msg


class TestMixedWarningPreview:
    async def _send(self, monkeypatch, chat, msg):
        import config
        from SWAGGYMUSIC import app

        monkeypatch.setattr(config, "LOGGER_ID", -1005550013, raising=False)
        sent = AsyncMock(return_value=SimpleNamespace(id=1))
        monkeypatch.setattr(app, "send_message", sent)
        logger_mod._DELIVERED_EVENTS.clear()
        await logger_mod.log_approval_mixed_warning(
            chat, msg, ["john"], ["stranger"],
        )
        return sent.await_args.kwargs.get("text") or sent.await_args.args[-1]

    async def test_text_post_preview(self, monkeypatch):
        chat, msg = _mixed_message(text="team up @john and @stranger")
        text = await self._send(monkeypatch, chat, msg)
        assert small_caps("Preview") in text
        assert "team up @john and @stranger" in text

    async def test_caption_post_preview(self, monkeypatch):
        chat, msg = _mixed_message(caption="photo promo @john @stranger")
        text = await self._send(monkeypatch, chat, msg)
        assert "photo promo @john @stranger" in text

    async def test_media_only_falls_back_like_deletion_logs(self, monkeypatch):
        chat, msg = _mixed_message(media_name="Photo")
        text = await self._send(monkeypatch, chat, msg)
        assert "[Photo]" in text

    async def test_long_text_is_safely_truncated(self, monkeypatch):
        chat, msg = _mixed_message(text="x" * (logger_mod.MAX_PREVIEW + 100))
        text = await self._send(monkeypatch, chat, msg)
        i = text.find(small_caps("Preview"))
        tail = text[i:i + 900]
        assert "…" in tail
        # never overflows the Telegram message limit
        assert len(text) <= logger_mod.MAX_LOG_TEXT + 40

    async def test_preview_is_html_escaped(self, monkeypatch):
        chat, msg = _mixed_message(text="<b>evil</b> & <script>")
        text = await self._send(monkeypatch, chat, msg)
        assert "<b>evil</b>" not in text.split(small_caps("Preview"))[-1]
        assert "&lt;b&gt;evil&lt;/b&gt;" in text

    async def test_keep_decision_untouched(self):
        """The preview helper is formatting-only: it never marks/rejects."""
        from SWAGGYMUSIC.utils import approval_policy
        chat, msg = _mixed_message(text="hello @stranger")
        logger_mod._message_preview_line(msg)
        assert not approval_policy.was_rejected(chat.id, msg.id)


# ---------------------------------------------------------------------------
# Issue 5 — the bot's username is never the channel title
# ---------------------------------------------------------------------------

class TestChannelTitleNeverBot:
    def test_bot_object_is_never_a_title(self):
        bot = SimpleNamespace(id=9999999, first_name="ManagementTrialBot",
                              username="ManagementTrialBot", is_self=True,
                              is_bot=True)
        assert logger_mod._format_channel_title(bot) == "Not Available"

    def test_any_bot_account_is_never_a_title(self):
        bot = SimpleNamespace(id=123, first_name="Other Bot", is_bot=True)
        assert logger_mod._format_channel_title(bot) == "Not Available"

    def test_real_channel_title_shown(self):
        chat = SimpleNamespace(id=-1001234567814, title="My Real Channel",
                               username="mychannel")
        assert logger_mod._format_channel_title(chat) == "My Real Channel"

    def test_missing_title_is_neutral(self):
        chat = SimpleNamespace(id=-1001234567815)
        assert logger_mod._format_channel_title(chat) == "Not Available"

    def test_none_is_neutral(self):
        assert logger_mod._format_channel_title(None) == "Not Available"

    async def test_log_keeps_channel_id_separate(self, monkeypatch):
        import config
        from SWAGGYMUSIC import app

        monkeypatch.setattr(config, "LOGGER_ID", -1005550016, raising=False)
        sent = AsyncMock(return_value=SimpleNamespace(id=1))
        monkeypatch.setattr(app, "send_message", sent)
        logger_mod._DELIVERED_EVENTS.clear()
        bot = SimpleNamespace(id=9999999, first_name="ManagementTrialBot",
                              username="ManagementTrialBot", is_self=True,
                              is_bot=True)
        await logger_mod.log_setdelay_change(bot, None, "ENABLED", delay_value="5m")
        text = sent.await_args.kwargs.get("text") or sent.await_args.args[-1]
        # the bot's name appears NOWHERE in the log (not as title, not as
        # username) and the numeric ID is still reported separately
        assert "ManagementTrialBot" not in text
        assert "Not Available" in text          # neutral title fallback
        assert small_caps("Channel ID") in text  # ID reported separately
        assert "-1001234567814" not in text      # the bot id is not used as the channel id
        assert "ENABLED" in text


# ---------------------------------------------------------------------------
# Issue 8 — shared small-caps helper; dynamic content untouched
# ---------------------------------------------------------------------------

class TestSmallCapsHelper:
    def test_ascii_letters_convert(self):
        assert small_caps("Channel ID") == "Cʜᴀɴɴᴇʟ ID"  # s/x stay normal
        assert small_caps("Status") == "Sᴛᴀᴛᴜs"

    def test_no_s_and_x_forms_exist(self):
        # Unicode has no small-capital S/X — they must remain untouched
        assert "s" in small_caps("Status") and "x" in small_caps("Mixed")

    def test_digits_punctuation_emoji_untouched(self):
        raw = "📌 3.5 -100123 (2026) 🚀"
        assert small_caps(raw) == raw          # no letters → unchanged

    def test_dynamic_values_stay_normal_in_logs(self, monkeypatch):
        import config
        from SWAGGYMUSIC import app

        monkeypatch.setattr(config, "LOGGER_ID", -1005550017, raising=False)
        sent = AsyncMock(return_value=SimpleNamespace(id=1))
        monkeypatch.setattr(app, "send_message", sent)
        logger_mod._DELIVERED_EVENTS.clear()
        chat = SimpleNamespace(id=-1001234567818, title="My_chan_99",
                               username=None)
        user = SimpleNamespace(id=5, first_name="Admin Guy", username=None)
        import asyncio
        asyncio.get_event_loop().run_until_complete(
            logger_mod.log_setdelay_change(chat, user, "ENABLED", delay_value="22 hours"),
        )
        text = sent.await_args.kwargs.get("text") or sent.await_args.args[-1]
        # dynamic values in normal readable text
        assert "My_chan_99" in text and "22 hours" in text and "ENABLED" in text
        # static label small-caps
        assert small_caps("Channel") in text

    def test_html_structure_and_entities_survive(self, monkeypatch):
        """The log stays valid Telegram HTML: tags/links intact, user
        content escaped."""
        import config
        from SWAGGYMUSIC import app

        monkeypatch.setattr(config, "LOGGER_ID", -1005550018, raising=False)
        sent = AsyncMock(return_value=SimpleNamespace(id=1))
        monkeypatch.setattr(app, "send_message", sent)
        logger_mod._DELIVERED_EVENTS.clear()
        chat = SimpleNamespace(id=-1001234567819, title="A<b>c", username=None)
        import asyncio
        asyncio.get_event_loop().run_until_complete(
            logger_mod.log_channel_first_seen(chat),
        )
        text = sent.await_args.kwargs.get("text") or sent.await_args.args[-1]
        assert "<b>" in text                       # markup intact
        assert "A&lt;b&gt;c" in text               # user content escaped

    def test_schedule_ui_uses_the_central_helper(self):
        from SWAGGYMUSIC.plugins.misc.schedule import _sc
        from SWAGGYMUSIC.utils.text_style import small_caps as _central
        assert _sc("Cancel") == _central("Cancel")
