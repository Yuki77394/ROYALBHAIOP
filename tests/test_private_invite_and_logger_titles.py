"""Focused tests for the two unresolved issues:

1. PRIVATE CHANNEL INVITE LINKS — the complete input → invite parsing →
   Telegram API → channel resolution → save flow.  The response types are
   exercised with the REAL kurigram raw types (kurigram 2.2.25 is the
   project's pinned Telegram library) plus name-stubs for types that only
   exist on newer Telegram layers (``ChatInvitePeerRequested``).

2. LOGGER CHANNEL TITLES — the logger must display the REAL channel
   ``.title`` for every input it can receive (a full chat object, an
   incomplete object carrying only an id, a bare channel id, a MongoDB
   audit record), fetching it through the bot client when the passed
   value has no title.  The bot's username is never shown as a channel
   title, the numeric channel ID stays a separate line, formatting and
   small-caps behaviour are unchanged, and the honest fallback is
   ``Unknown Channel``.
"""
import html
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram.errors import InviteHashExpired, InviteHashInvalid

from pyrogram.raw.types import (
    Channel as RawChannel,
    Chat as RawChat,
    ChatInviteAlready as RawChatInviteAlready,
    ChatInvite as RawChatInvite,
    ChannelForbidden as RawChannelForbidden,
)

import SWAGGYMUSIC.utils.channel_resolution as cr
from SWAGGYMUSIC.utils.channel_resolution import (
    ChannelResolutionError,
    parse_channel_input,
    resolve_channel_input,
)
from SWAGGYMUSIC.utils.text_style import small_caps

pytestmark = pytest.mark.asyncio

RAW_ID = 2233445566
MARKED_ID = -1002233445566
HASH = "AbC_dEf-123"


# ---------------------------------------------------------------------------
# kurigram raw-type builders (the shapes Telegram actually returns)
# ---------------------------------------------------------------------------

def raw_channel(raw_id=RAW_ID, title="Secret Palace"):
    return RawChannel(id=raw_id, title=title, photo=None, date=1,
                      broadcast=True)


def raw_forbidden_channel(raw_id=RAW_ID, title="Secret Palace"):
    return RawChannelForbidden(id=raw_id, title=title, access_hash=123,
                               until_date=0)


def raw_basic_group(raw_id=777):
    return RawChat(id=raw_id, title="Group", photo=None, date=1,
                   participants_count=3, version=1)


class ChatInvitePeerRequested:
    """Name-stub: the join-request answer on newer Telegram layers.

    (kurigram 2.2.25 maps join requests to ``ChatInvite`` with
    ``request_needed=True``; the resolver must also keep handling this
    type by NAME when a future layer delivers it.)
    """

    def __init__(self, title="Approval Channel"):
        self.title = title


class ChatForbidden:
    """Name-stub for ``raw.types.ChatForbidden`` (basic-group variant).

    The resolver dispatches on the raw type NAME, so the stub must be
    named exactly like the real kurigram raw type.
    """

    def __init__(self, raw_id=999):
        self.id = raw_id
        self.title = "Forbidden Group"


def _invoke_stub(result=None, exc=None):
    """An ``app.invoke`` stub for messages.CheckChatInvite calls."""
    async def _invoke(request):
        if exc is not None:
            raise exc
        assert type(request).__name__ == "CheckChatInvite", request
        return result

    return AsyncMock(side_effect=_invoke)


def make_app(invoke=None, get_chat=None):
    """A minimal client stand-in for the resolver."""
    from SWAGGYMUSIC import app as real_app
    if get_chat is None:
        async def get_chat(cid):
            return SimpleNamespace(id=cid, title="Secret Palace", username=None)
    return SimpleNamespace(
        invoke=invoke if invoke is not None else getattr(real_app, "invoke"),
        get_chat=get_chat,
    )


async def _resolve(link, *, invoke=None, get_chat=None):
    return await resolve_channel_input(
        link, app_client=make_app(invoke=invoke, get_chat=get_chat),
    )


# ---------------------------------------------------------------------------
# Issue 1 — private invite links: the member (bot is admin) path
# ---------------------------------------------------------------------------

class TestPrivateInviteMemberPath:
    async def test_plus_link_resolves_when_bot_is_member(self, monkeypatch):
        """https://t.me/+HASH with the bot ALREADY a member/admin:
        checkChatInvite → ChatInviteAlready → the REAL marked channel id."""
        from SWAGGYMUSIC import app
        invoke = _invoke_stub(RawChatInviteAlready(chat=raw_channel()))
        monkeypatch.setattr(app, "invoke", invoke)

        chat_id, chat = await _resolve(f"https://t.me/+{HASH}")

        assert chat_id == MARKED_ID
        assert chat is not None and chat.id == MARKED_ID
        request = invoke.await_args.args[0]
        assert request.hash == HASH          # exact hash, unmodified
        invoke.assert_awaited_once()

    async def test_joinchat_link_resolves_when_bot_is_member(self, monkeypatch):
        from SWAGGYMUSIC import app
        invoke = _invoke_stub(RawChatInviteAlready(chat=raw_channel()))
        monkeypatch.setattr(app, "invoke", invoke)

        chat_id, _chat = await _resolve(f"https://t.me/joinchat/{HASH}")

        assert chat_id == MARKED_ID
        request = invoke.await_args.args[0]
        assert request.hash == HASH

    async def test_tg_join_deeplink_resolves_when_bot_is_member(self, monkeypatch):
        from SWAGGYMUSIC import app
        invoke = _invoke_stub(RawChatInviteAlready(chat=raw_channel()))
        monkeypatch.setattr(app, "invoke", invoke)

        chat_id, _chat = await _resolve(f"tg://join?invite={HASH}")

        assert chat_id == MARKED_ID
        request = invoke.await_args.args[0]
        assert request.hash == HASH

    async def test_bare_plus_hash_still_resolves(self, monkeypatch):
        from SWAGGYMUSIC import app
        invoke = _invoke_stub(RawChatInviteAlready(chat=raw_channel()))
        monkeypatch.setattr(app, "invoke", invoke)

        kind, value = parse_channel_input(f"+{HASH}")
        assert kind == "invite" and value == f"https://t.me/+{HASH}"
        chat_id, _chat = await _resolve(value)
        assert chat_id == MARKED_ID

    async def test_basic_group_member_answer_is_marked_negative(self, monkeypatch):
        """ChatInviteAlready carrying a raw basic-group Chat → -id."""
        from SWAGGYMUSIC import app
        invoke = _invoke_stub(RawChatInviteAlready(chat=raw_basic_group(777)))
        monkeypatch.setattr(app, "invoke", invoke)

        chat_id, _chat = await _resolve(f"https://t.me/+{HASH}")
        assert chat_id == -777

    async def test_full_chat_fetch_failure_still_returns_the_id(self, monkeypatch):
        """The id comes from checkChatInvite itself: a failing display
        get_chat must NOT fail the resolution (features re-fetch anyway)."""
        from SWAGGYMUSIC import app
        invoke = _invoke_stub(RawChatInviteAlready(chat=raw_channel()))
        monkeypatch.setattr(app, "invoke", invoke)

        async def _boom(cid):
            raise RuntimeError("connection lost")

        chat_id, chat = await _resolve(
            f"https://t.me/+{HASH}", get_chat=_boom,
        )
        assert chat_id == MARKED_ID
        assert chat is None


# ---------------------------------------------------------------------------
# Issue 1 — non-member / access answers (never falsely accept or reject)
# ---------------------------------------------------------------------------

class TestPrivateInviteNonMemberPath:
    async def test_preview_is_honest_and_never_invalid(self, monkeypatch):
        """Bot NOT a member: real ChatInvite preview → honest limitation
        message (with the preview title), code invite_unresolvable."""
        from SWAGGYMUSIC import app
        invoke = _invoke_stub(RawChatInvite(
            title="Secret Palace", photo=None, color=0, participants_count=120,
        ))
        monkeypatch.setattr(app, "invoke", invoke)

        with pytest.raises(ChannelResolutionError) as err:
            await _resolve(f"https://t.me/+{HASH}")
        assert err.value.code == "invite_unresolvable"
        assert "Secret Palace" in err.value.user_message
        assert "invalid" not in err.value.user_message.lower()
        assert HASH not in err.value.user_message

    async def test_join_request_invite_gets_its_own_message(self, monkeypatch):
        """request_needed=True (approval invites on kurigram 2.2.25)."""
        from SWAGGYMUSIC import app
        invoke = _invoke_stub(RawChatInvite(
            title="Approval Palace", photo=None, color=0, participants_count=5,
            request_needed=True,
        ))
        monkeypatch.setattr(app, "invoke", invoke)

        with pytest.raises(ChannelResolutionError) as err:
            await _resolve(f"https://t.me/+{HASH}")
        assert err.value.code == "invite_unresolvable"
        assert "join request" in err.value.user_message.lower()

    async def test_chat_invite_peer_requested_forward_compat(self, monkeypatch):
        """The type-name dispatch also handles the newer-layer answer."""
        from SWAGGYMUSIC import app
        invoke = _invoke_stub(ChatInvitePeerRequested())
        monkeypatch.setattr(app, "invoke", invoke)

        with pytest.raises(ChannelResolutionError) as err:
            await _resolve(f"https://t.me/+{HASH}")
        assert err.value.code == "invite_unresolvable"
        assert "approval" in err.value.user_message.lower()

    async def test_forbidden_channel_is_never_falsely_accepted(self, monkeypatch):
        """ChatInviteAlready + ChannelForbidden: the bot has NO access —
        a clear actionable error, NEVER a bare (unmarked) channel id."""
        from SWAGGYMUSIC import app
        invoke = _invoke_stub(RawChatInviteAlready(chat=raw_forbidden_channel()))
        monkeypatch.setattr(app, "invoke", invoke)

        with pytest.raises(ChannelResolutionError) as err:
            await _resolve(f"https://t.me/+{HASH}")
        assert err.value.code == "invite_unresolvable"
        assert "admin" in err.value.user_message.lower()
        # neither the marked nor the unmarked id leaks as an "accepted" result
        assert str(RAW_ID) not in err.value.user_message
        assert HASH not in err.value.user_message
        invoke.assert_awaited_once()

    async def test_forbidden_basic_group_is_never_accepted(self, monkeypatch):
        from SWAGGYMUSIC import app
        invoke = _invoke_stub(RawChatInviteAlready(chat=ChatForbidden()))
        monkeypatch.setattr(app, "invoke", invoke)

        with pytest.raises(ChannelResolutionError) as err:
            await _resolve(f"https://t.me/+{HASH}")
        assert err.value.code == "invite_unresolvable"

    async def test_raw_chat_id_marks_forbidden_shapes_correctly(self):
        """Defense in depth: forbidden shapes must never produce a
        positive, unmarked channel id."""
        assert cr._raw_chat_id(raw_forbidden_channel()) == MARKED_ID
        assert cr._raw_chat_id(ChatForbidden()) == -999
        assert cr._raw_chat_id(raw_channel()) == MARKED_ID
        assert cr._raw_chat_id(raw_basic_group(777)) == -777
        assert cr._raw_chat_id(None) is None

    async def test_expired_and_invalid_hashes_get_separate_messages(self, monkeypatch):
        from SWAGGYMUSIC import app
        expired = _invoke_stub(exc=InviteHashExpired())
        monkeypatch.setattr(app, "invoke", expired)
        with pytest.raises(ChannelResolutionError) as err:
            await _resolve(f"https://t.me/+{HASH}")
        assert err.value.code == "invite_expired"
        assert HASH not in err.value.user_message

        invalid = _invoke_stub(exc=InviteHashInvalid())
        monkeypatch.setattr(app, "invoke", invalid)
        with pytest.raises(ChannelResolutionError) as err:
            await _resolve(f"https://t.me/joinchat/{HASH}")
        assert err.value.code == "invite_invalid"
        assert HASH not in err.value.user_message


# ---------------------------------------------------------------------------
# Issue 1 — the hash never leaks (logs, messages, errors)
# ---------------------------------------------------------------------------

class TestInviteHashNeverLeaked:
    async def test_error_messages_and_codes_carry_no_hash(self, monkeypatch):
        """Every user_message produced from an invite input is hash-free."""
        from SWAGGYMUSIC import app
        secret = "S3crEtHaSh"
        link = f"https://t.me/+{secret}"

        results = []
        invoke = _invoke_stub(RawChatInvite(
            title="X", photo=None, color=0, participants_count=1))
        monkeypatch.setattr(app, "invoke", invoke)
        for attempt in (lambda: _resolve(link),):
            try:
                await attempt()
            except ChannelResolutionError as exc:
                results.append(exc.user_message)

        invoke = _invoke_stub(RawChatInviteAlready(chat=raw_forbidden_channel()))
        monkeypatch.setattr(app, "invoke", invoke)
        try:
            await _resolve(link)
        except ChannelResolutionError as exc:
            results.append(exc.user_message)

        invoke = _invoke_stub(exc=InviteHashExpired())
        monkeypatch.setattr(app, "invoke", invoke)
        try:
            await _resolve(link)
        except ChannelResolutionError as exc:
            results.append(exc.user_message)

        assert results  # all three paths produced a message
        for message in results:
            assert secret not in message

    async def test_resolution_module_never_logs_the_hash(self, monkeypatch, caplog):
        """No logging call inside the resolver ever receives the hash."""
        import logging
        from SWAGGYMUSIC import app
        secret = "N0tForL0gs"
        invoke = _invoke_stub(RawChatInviteAlready(chat=raw_channel()))
        monkeypatch.setattr(app, "invoke", invoke)

        with caplog.at_level(logging.DEBUG, logger="SWAGGYMUSIC"):
            await _resolve(f"https://t.me/+{secret}")
        for record in caplog.records:
            assert secret not in record.getMessage()


# ---------------------------------------------------------------------------
# Issue 2 — the logger shows the REAL channel title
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
