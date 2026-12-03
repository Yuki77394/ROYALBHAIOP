"""Focused tests for two areas:

1. CHANNEL INPUT IS NUMERIC-ID-ONLY — the private-chat wizards accept
   ONLY the numeric Telegram Channel ID (like ``-100123456789``).
   t.me links, private/approval invite links, @usernames and bare
   usernames are REJECTED with one clear error that asks for the
   numeric Channel ID.  No Telegram API call is ever made during
   parsing/resolution, and the rejected input is never echoed back
   (no hashes, no links).

2. LOGGER CHANNEL TITLES — the logger must display the REAL channel
   ``.title`` for every input it can receive (a full chat object, an
   incomplete object carrying only an id, a bare channel id, a MongoDB
   audit record), fetching it through the bot client when the passed
   value has no title.  The bot's username is never shown as a channel
   title, the numeric channel ID stays a separate line, formatting and
   small-caps behaviour are unchanged, and the honest fallback is
   ``Unknown Channel``.
"""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from SWAGGYMUSIC.utils.channel_resolution import (
    ChannelResolutionError,
    resolve_channel_input,
)
from SWAGGYMUSIC.utils.text_style import small_caps

pytestmark = pytest.mark.asyncio

MARKED_ID = -1002233445566
HASH = "AbC_dEf-123"


def make_app(invoke=None, get_chat=None):
    """A minimal client stand-in for the resolver."""
    return SimpleNamespace(
        invoke=invoke if invoke is not None else AsyncMock(),
        get_chat=get_chat if get_chat is not None else AsyncMock(),
    )


async def _resolve(raw, *, invoke=None, get_chat=None):
    return await resolve_channel_input(
        raw, app_client=make_app(invoke=invoke, get_chat=get_chat),
    )


# ---------------------------------------------------------------------------
# Part 1 — the numeric Channel ID is the only accepted input
# ---------------------------------------------------------------------------

class TestNumericIdOnly:
    async def test_numeric_ids_pass_through_without_any_api_call(self):
        get_chat, invoke = AsyncMock(), AsyncMock()
        chat_id, chat = await _resolve(
            "-1002233445566", invoke=invoke, get_chat=get_chat,
        )
        assert chat_id == MARKED_ID
        assert chat is None
        get_chat.assert_not_awaited()
        invoke.assert_not_awaited()

    async def test_compact_numeric_id_also_passes(self):
        chat_id, _chat = await _resolve("-123")
        assert chat_id == -123

    @pytest.mark.parametrize("raw", [
        f"https://t.me/+{HASH}",            # private invite link
        f"https://t.me/joinchat/{HASH}",    # legacy invite form
        f"tg://join?invite={HASH}",         # deep-link invite form
        f"+{HASH}",                         # bare share-sheet form
        "https://t.me/mychannel",           # public link
        "t.me/mychannel",
        "@mychannel",                       # username
        "mychannel",                        # bare username
    ])
    async def test_link_and_username_forms_are_rejected(self, raw):
        get_chat, invoke = AsyncMock(), AsyncMock()
        with pytest.raises(ChannelResolutionError) as err:
            await _resolve(raw, invoke=invoke, get_chat=get_chat)
        assert err.value.code == "invalid_input"
        assert small_caps("Invalid Channel ID") in err.value.user_message
        # the error teaches the accepted numeric form
        assert "-100123456789" in err.value.user_message
        # no Telegram API call is made for a rejected input
        get_chat.assert_not_awaited()
        invoke.assert_not_awaited()

    async def test_garbage_and_empty_inputs_are_rejected(self):
        for raw in ("", "   ", "not a channel!!", "!!", "12 34", "1_000"):
            with pytest.raises(ChannelResolutionError) as err:
                await _resolve(raw)
            assert err.value.code == "invalid_input"


# ---------------------------------------------------------------------------
# Part 1 — the rejection never leaks the rejected link/hash
# ---------------------------------------------------------------------------

class TestRejectedInputNeverLeaked:
    async def test_error_message_carries_no_hash(self):
        secret = "S3crEtHaSh"
        with pytest.raises(ChannelResolutionError) as err:
            await _resolve(f"https://t.me/+{secret}")
        assert secret not in err.value.user_message

    async def test_resolution_module_never_logs_the_hash(self, monkeypatch, caplog):
        """No logging call inside the resolver ever receives the hash."""
        secret = "N0tForL0gs"
        with caplog.at_level(logging.DEBUG, logger="SWAGGYMUSIC"):
            with pytest.raises(ChannelResolutionError):
                await _resolve(f"https://t.me/+{secret}")
        for record in caplog.records:
            assert secret not in record.getMessage()

# ---------------------------------------------------------------------------
# Part 2 — the logger shows the REAL channel title
# ---------------------------------------------------------------------------

def _logger_env(monkeypatch):
    """LOGGER_ID configured, send_message mocked, fresh title cache."""
    import config
    from SWAGGYMUSIC import app
    from SWAGGYMUSIC.utils import logger as logger_mod

    monkeypatch.setattr(config, "LOGGER_ID", -1005550002, raising=False)
    sent = AsyncMock(return_value=SimpleNamespace(id=555002))
    monkeypatch.setattr(app, "send_message", sent)
    logger_mod._DELIVERED_EVENTS.clear()
    logger_mod._TITLE_CACHE.clear()
    return logger_mod, sent


def _text_of(sent):
    return sent.await_args.kwargs.get("text") or sent.await_args.args[-1]


class TestLoggerFetchesRealChannelTitle:
    async def test_incomplete_object_with_id_fetches_real_title(self, monkeypatch):
        """A chat object that only carries an id (no title): the logger
        fetches the channel through the bot client and shows .title."""
        logger_mod, sent = _logger_env(monkeypatch)
        from SWAGGYMUSIC import app

        incomplete = SimpleNamespace(id=-1001234567901)  # no title at all
        monkeypatch.setattr(app, "get_chat", AsyncMock(return_value=SimpleNamespace(
            id=-1001234567901, title="The Real Channel", username="realchan")))

        await logger_mod.log_setdelay_change(incomplete, None, "ENABLED",
                                             delay_value="5m")
        text = _text_of(sent)
        assert f"<b>{small_caps('Channel')}:</b> The Real Channel" in text
        assert "@realchan" in text                 # fetched username too
        assert "-1001234567901" in text            # ID stays a separate line
        assert "Unknown Channel" not in text

    async def test_channel_id_input_fetches_title(self, monkeypatch):
        """log_schedule_change receives a bare channel ID + no title:
        fetch the real title through the bot client."""
        logger_mod, sent = _logger_env(monkeypatch)
        from SWAGGYMUSIC import app

        monkeypatch.setattr(app, "get_chat", AsyncMock(return_value=SimpleNamespace(
            id=-1001234567902, title="Scheduled Channel", username=None)))

        await logger_mod.log_schedule_change(
            -1001234567902, None, None, "SENT", schedule_id=3,
        )
        text = _text_of(sent)
        assert f"<b>{small_caps('Channel')}:</b> Scheduled Channel" in text
        assert "-1001234567902" in text
        assert "Unknown Channel" not in text

    async def test_deletion_record_without_title_fetches_by_chat_id(self, monkeypatch):
        """send_post_deletion_log: record lacks channel_title → fetch."""
        logger_mod, sent = _logger_env(monkeypatch)
        from SWAGGYMUSIC import app

        monkeypatch.setattr(app, "get_chat", AsyncMock(return_value=SimpleNamespace(
            id=-1006660011, title="Audited Channel", username=None)))

        record = {
            "event_key": "-1006660011:92001",
            "chat_id": -1006660011,
            "message_id": 92001,
            "reason": "GAP_REJECT",
            "source": "SETGAP",
            "content_text": "hello",
            "media_type": "text",
        }
        outcome, _mid = await logger_mod.send_post_deletion_log(
            record, kind="deleted", event_key=record["event_key"],
        )
        assert outcome == "sent"
        text = _text_of(sent)
        assert "Audited Channel" in text
        assert "Unknown Channel" not in text
        # the caller's dict is never mutated
        assert "channel_title" not in record

    async def test_fetched_title_is_html_escaped(self, monkeypatch):
        logger_mod, sent = _logger_env(monkeypatch)
        from SWAGGYMUSIC import app

        incomplete = SimpleNamespace(id=-1001234567903)
        monkeypatch.setattr(app, "get_chat", AsyncMock(return_value=SimpleNamespace(
            id=-1001234567903, title="<b>Evil & Co</b>", username=None)))

        await logger_mod.log_setgap_change(incomplete, None, "ENABLED",
                                           gap_value="1m")
        text = _text_of(sent)
        assert "&lt;b&gt;Evil &amp; Co&lt;/b&gt;" in text
        assert "<b>Evil" not in text

    async def test_one_get_chat_call_serves_two_logs(self, monkeypatch):
        """The title cache: two logs for the same channel → ONE fetch."""
        logger_mod, sent = _logger_env(monkeypatch)
        from SWAGGYMUSIC import app

        get_chat = AsyncMock(return_value=SimpleNamespace(
            id=-1001234567904, title="Cached Chan", username=None))
        monkeypatch.setattr(app, "get_chat", get_chat)
        incomplete = SimpleNamespace(id=-1001234567904)

        await logger_mod.log_setdelay_change(incomplete, None, "ENABLED", delay_value="1m")
        await logger_mod.log_setgap_change(incomplete, None, "ENABLED", gap_value="2m")
        get_chat.assert_awaited_once()
        assert sent.await_count == 2
        for _ in range(2):
            assert "Cached Chan" in (_text_of(sent))

    async def test_unfetchable_title_is_not_hammered(self, monkeypatch):
        """A failing fetch is negative-cached: the next log does not
        call get_chat again immediately."""
        logger_mod, sent = _logger_env(monkeypatch)
        from SWAGGYMUSIC import app

        get_chat = AsyncMock(side_effect=RuntimeError("network down"))
        monkeypatch.setattr(app, "get_chat", get_chat)
        incomplete = SimpleNamespace(id=-1001234567905)

        await logger_mod.log_setdelay_change(incomplete, None, "ENABLED", delay_value="1m")
        await logger_mod.log_setgap_change(incomplete, None, "ENABLED", gap_value="2m")
        assert get_chat.await_count == 1
        assert "Unknown Channel" in _text_of(sent)


class TestLoggerNeverShowsBotUsername:
    async def test_bot_object_never_used_and_never_fetched(self, monkeypatch):
        """A bot object stays 'Not Available' and triggers NO fetch."""
        logger_mod, sent = _logger_env(monkeypatch)
        from SWAGGYMUSIC import app

        get_chat = AsyncMock()
        monkeypatch.setattr(app, "get_chat", get_chat)
        bot = SimpleNamespace(id=9999999, first_name="ManagementTrialBot",
                              username="ManagementTrialBot", is_self=True,
                              is_bot=True)

        await logger_mod.log_setdelay_change(bot, None, "ENABLED", delay_value="5m")
        text = _text_of(sent)
        get_chat.assert_not_awaited()              # the bot is never fetched
        assert "ManagementTrialBot" not in text    # never the username
        assert "Not Available" in text             # pre-existing neutral label
        assert small_caps("Channel ID") in text    # ID stays separate

    async def test_none_chat_shows_unknown_channel(self, monkeypatch):
        """chat=None (no id to fetch from) → the honest new fallback."""
        logger_mod, sent = _logger_env(monkeypatch)
        from SWAGGYMUSIC import app

        get_chat = AsyncMock()
        monkeypatch.setattr(app, "get_chat", get_chat)

        await logger_mod.log_setdelay_change(None, None, "ENABLED", delay_value="5m")
        text = _text_of(sent)
        assert f"<b>{small_caps('Channel')}:</b> Unknown Channel" in text
        get_chat.assert_not_awaited()              # no id → nothing to fetch

    async def test_fetch_failure_shows_unknown_channel_not_bot(self, monkeypatch):
        logger_mod, sent = _logger_env(monkeypatch)
        from SWAGGYMUSIC import app

        monkeypatch.setattr(app, "get_chat",
                            AsyncMock(side_effect=RuntimeError("down")))
        incomplete = SimpleNamespace(id=-1001234567906)

        await logger_mod.log_setanonymous_change(incomplete, None, "ENABLED")
        text = _text_of(sent)
        assert "Unknown Channel" in text
        assert "stub_bot" not in text              # never the bot's username

    async def test_full_object_title_unchanged_without_fetch(self, monkeypatch):
        """Existing behaviour: a real title on the object is used as-is,
        with NO get_chat call and NO label change."""
        logger_mod, sent = _logger_env(monkeypatch)
        from SWAGGYMUSIC import app

        get_chat = AsyncMock()
        monkeypatch.setattr(app, "get_chat", get_chat)
        chat = SimpleNamespace(id=-1001234567907, title="My Chan", username="mc")

        await logger_mod.log_setdelay_change(chat, None, "ENABLED", delay_value="5m")
        get_chat.assert_not_awaited()
        text = _text_of(sent)
        assert "My Chan" in text and "@mc" in text
        assert "Unknown Channel" not in text

    async def test_formatting_and_smallcaps_preserved(self, monkeypatch):
        """Headers, small-caps vocabulary and the ID/username lines are
        byte-for-byte the established format."""
        logger_mod, sent = _logger_env(monkeypatch)
        from SWAGGYMUSIC import app

        monkeypatch.setattr(app, "get_chat", AsyncMock(return_value=SimpleNamespace(
            id=-1001234567908, title="Fetched", username="fx")))
        await logger_mod.log_setdelay_change(
            SimpleNamespace(id=-1001234567908), None, "ENABLED", delay_value="5m",
        )
        text = _text_of(sent)
        assert small_caps("Setdelay Enabled") in text
        assert f"<b>{small_caps('Channel')}:</b> Fetched" in text
        assert f"<b>{small_caps('Channel ID')}:</b> <code>-1001234567908</code>" in text
        assert f"<b>{small_caps('Username')}:</b> @fx" in text
        assert small_caps("Source") in text
        assert small_caps("Time") in text and "IST" in text

    async def test_deletion_record_unfetchable_shows_unknown_channel(self, monkeypatch):
        logger_mod, sent = _logger_env(monkeypatch)
        from SWAGGYMUSIC import app

        monkeypatch.setattr(app, "get_chat",
                            AsyncMock(side_effect=RuntimeError("down")))
        record = {
            "event_key": "-1006660012:92002",
            "chat_id": -1006660012,
            "message_id": 92002,
            "reason": "GAP_REJECT",
            "source": "SETGAP",
            "content_text": "hi",
            "media_type": "text",
        }
        await logger_mod.send_post_deletion_log(
            record, kind="deleted", event_key=record["event_key"],
        )
        text = _text_of(sent)
        assert small_caps("Unknown Channel") in text or "Unknown Channel" in text
        assert "-1006660012" in text               # ID still reported

    async def test_sync_formatter_behaviour_unchanged(self):
        """The pinned legacy behaviour of the sync formatter is intact."""
        from SWAGGYMUSIC.utils import logger as logger_mod

        bot = SimpleNamespace(id=9, first_name="B", username="b",
                              is_self=True, is_bot=True)
        assert logger_mod._format_channel_title(bot) == "Not Available"
        assert logger_mod._format_channel_title(None) == "Not Available"
        assert logger_mod._format_channel_title(
            SimpleNamespace(id=-1001234567909)) == "Not Available"
        assert logger_mod._format_channel_title(
            SimpleNamespace(id=-1001234567909, title="T")) == "T"
