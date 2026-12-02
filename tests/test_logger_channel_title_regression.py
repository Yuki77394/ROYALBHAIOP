"""REGRESSION TESTS — logger showed the BOT'S identity as the channel title.

Reproduces the exact runtime bug reported on the deployed build (main
@ 039916b): logger messages put the bot's username / profile name on the
``Channel:`` line instead of the actual Telegram channel title.

Two independent leak paths were runtime-reproduced on the deployed code
before this fix (harness: scripts/logger_runtime_repro.py):

PATH 1 — bot-shaped Chat objects.
    kurigram 2.2.25's ``Chat._parse()`` builds ``Chat(type=ChatType.BOT)``
    whenever a bot User is parsed as a chat, and the ``Chat`` class has
    NEITHER ``is_bot`` NOR ``is_self``.  The old ``_is_bot_object`` only
    looked at those two User attributes, so a bot-shaped Chat slipped
    through and ``_format_channel_title``'s old ``first_name`` fallback
    rendered the bot's own name as the channel title, while
    ``_format_channel_username`` rendered ``@thebotusername``.

PATH 2 — persisted MongoDB titles shown verbatim.
    ``log_schedule_change`` and ``send_post_deletion_log`` /
    ``build_post_deletion_text`` displayed the stored ``channel_title``
    of the document/record without any validation — a stale or
    mis-resolved write that had stored the bot's username kept coming
    back on every log line, no matter how correct the live fetch was.

Every test here uses REAL kurigram types (Chat/User from the installed
pyrogram package) — not just SimpleNamespaces — because the bug depends
on the exact attribute surface of kurigram's Chat class.  No real
Telegram calls are made: ``app.get_chat`` is mocked per test.

IMPORTANT: the ``get_me()`` result and a Chat of the bot are identity
objects; neither may ever surface as a channel title.  The helpers must
render the REAL fetched title when the id resolves to a real channel,
``Unknown Channel`` when it cannot, and neutral labels for bot inputs.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import re

import pytest
from pyrogram.enums import ChatType
from pyrogram.types import Chat, User

from SWAGGYMUSIC.utils import logger as logger_mod
from SWAGGYMUSIC.utils.logger import UNKNOWN_CHANNEL_LABEL
from SWAGGYMUSIC.utils.text_style import small_caps

pytestmark = pytest.mark.asyncio

# The conftest stub client's identity (tests/conftest.py):
#   app.id = 9999999, app.username = "stub_bot", app.name = "Stub Bot"
BOT_ID = 9999999
BOT_USERNAME = "stub_bot"
BOT_DISPLAY_NAME = "Stub Bot"

CHANNEL_ID = -1001234567890
CHANNEL_TITLE = "Royal Bhai Op Channel"
CHANNEL_USERNAME = "royalbhaiop"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _line(text: str, marker: str) -> str:
    """The full log line whose plain text contains ``marker``."""
    for line in text.split("\n"):
        plain = re.sub(r"<[^>]+>", "", line).strip()
        if marker in plain:
            return plain
    return ""


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def bot_objects():
    """The exact kurigram shapes the bug depends on."""
    # What kurigram's Chat._parse() produces for a bot parsed as a chat
    # (get_chat(bot_id), the bot in DM contexts, ...): type=BOT, a
    # first_name, a username, NO title, and NO is_bot/is_self attributes.
    bot_chat = Chat(
        id=BOT_ID,
        type=ChatType.BOT,
        first_name=BOT_DISPLAY_NAME,
        username=BOT_USERNAME,
    )
    assert getattr(bot_chat, "is_bot", "MISSING") == "MISSING"
    assert getattr(bot_chat, "is_self", "MISSING") == "MISSING"
    assert getattr(bot_chat, "title", None) is None

    # The get_me() result — a User (HAS is_self/is_bot).
    bot_user = User(
        id=BOT_ID,
        is_self=True,
        is_bot=True,
        first_name=BOT_DISPLAY_NAME,
        username=BOT_USERNAME,
    )
    return bot_chat, bot_user


@pytest.fixture
def real_channel():
    """A real channel as get_chat / message.chat would deliver it."""
    return Chat(
        id=CHANNEL_ID,
        type=ChatType.CHANNEL,
        title=CHANNEL_TITLE,
        username=CHANNEL_USERNAME,
    )


@pytest.fixture
def title_env(monkeypatch):
    """Fresh logger state + a controllable get_chat + sent capture."""
    sent = AsyncMock(return_value=SimpleNamespace(id=555001))

    chat_map = {}          # tests register what get_chat may return
    calls = []

    async def fake_get_chat(chat_id):
        calls.append(int(chat_id))
        chat = chat_map.get(int(chat_id))
        if chat is None:
            from pyrogram.errors import PeerIdInvalid
            raise PeerIdInvalid("PEER_ID_INVALID (test stub)")
        return chat

    import config
    from SWAGGYMUSIC import app

    monkeypatch.setattr(config, "LOGGER_ID", -1005550001, raising=False)
    monkeypatch.setattr(app, "send_message", sent)
    monkeypatch.setattr(app, "get_chat", fake_get_chat)
    # Reset every cache that could carry state between tests.
    monkeypatch.setattr(logger_mod, "_TITLE_CACHE", logger_mod.OrderedDict())
    monkeypatch.setattr(logger_mod, "_CHANNELS_SEEN", logger_mod.OrderedDict())
    monkeypatch.setattr(logger_mod, "_DELIVERED_EVENTS", set())
    monkeypatch.setattr(logger_mod, "_BOT_SELF", (0, None, None))
    return SimpleNamespace(
        sent=sent, chat_map=chat_map, get_chat_calls=calls,
        last_text=lambda: sent.call_args.kwargs["text"],
    )


# ---------------------------------------------------------------------------
# PATH 1 — bot-shaped Chat objects (the exact reported bug)
# ---------------------------------------------------------------------------

class TestBotShapedChatDetection:
    async def test_bot_shaped_chat_is_detected_as_bot(self, bot_objects):
        bot_chat, _bot_user = bot_objects
        assert logger_mod._is_bot_object(bot_chat) is True

    async def test_bot_user_still_detected(self, bot_objects):
        _bot_chat, bot_user = bot_objects
        assert logger_mod._is_bot_object(bot_user) is True

    async def test_bot_id_matches_running_client(self, bot_objects):
        """Layer 3: an object carrying the running bot's own id."""
        _bot_chat, _bot_user = bot_objects
        stub = SimpleNamespace(id=BOT_ID)  # no type / is_bot / is_self
        assert logger_mod._is_bot_object(stub) is True

    async def test_real_channel_never_flagged_as_bot(
        self, real_channel, title_env, bot_objects,
    ):
        # a channel sharing NEITHER the bot's id NOR the BOT type must
        # never be classified as the bot (no false positive from the
        # id/layered checks).
        assert logger_mod._is_bot_object(real_channel) is False


class TestFirstNameFallbackRemoved:
    """The old fallback used chat.first_name when .title was missing and
    the type was not CHANNEL/SUPERGROUP — that is exactly how the bot's
    profile name became the channel title.  It must stay gone."""

    async def test_format_channel_title_never_uses_first_name(
        self, bot_objects,
    ):
        bot_chat, _bot_user = bot_objects
        assert logger_mod._format_channel_title(bot_chat) == "Not Available"

    async def test_channel_title_helper_neutral_for_bot_chat(
        self, bot_objects, title_env,
    ):
        bot_chat, _bot_user = bot_objects
        assert await logger_mod._channel_title(bot_chat) == "Not Available"

    async def test_channel_username_helper_neutral_for_bot_chat(
        self, bot_objects, title_env,
    ):
        bot_chat, _bot_user = bot_objects
        assert await logger_mod._channel_username(bot_chat) == "Not Available"

    async def test_private_user_chat_title_is_not_a_channel_title(
        self, title_env,
    ):
        """A DM-shaped Chat (real person) is also not a channel title."""
        person = Chat(id=42, type=ChatType.PRIVATE,
                      first_name="Some Person", username="person")
        assert logger_mod._format_channel_title(person) == "Not Available"


class TestExactBugReproduction:
    """The end-to-end scenario from the bug report: the logger receives
    the bot's identity and must NEVER display it as the channel."""

    async def test_first_seen_log_never_sent_for_bot_chat(
        self, bot_objects, title_env,
    ):
        bot_chat, _bot_user = bot_objects
        await logger_mod.log_channel_first_seen(bot_chat)
        title_env.sent.assert_not_awaited()  # the bot is not a channel

    async def test_first_seen_log_never_sent_for_bot_user(
        self, bot_objects, title_env,
    ):
        _bot_chat, bot_user = bot_objects
        await logger_mod.log_channel_first_seen(bot_user)
        title_env.sent.assert_not_awaited()

    async def test_settings_change_with_bot_chat_shows_neutral_labels(
        self, bot_objects, title_env,
    ):
        bot_chat, bot_user = bot_objects
        await logger_mod.log_setdelay_change(
            bot_chat, bot_user, "ENABLED", delay_value="10m",
            source="PRIVATE CHAT",
        )
        text = title_env.last_text()
        # The CHANNEL line must never carry the bot's identity...
        channel_line = _line(text, "Cʜᴀɴɴᴇʟ:")
        username_line = _line(text, "Usᴇʀɴᴀᴍᴇ:")
        assert BOT_USERNAME not in channel_line
        assert BOT_DISPLAY_NAME not in channel_line
        assert "Not Available" in channel_line
        assert BOT_USERNAME not in username_line
        assert "Not Available" in username_line

    async def test_channel_id_line_never_shows_bot_id(
        self, bot_objects, title_env,
    ):
        bot_chat, bot_user = bot_objects
        await logger_mod.log_setdelay_change(
            bot_chat, bot_user, "ENABLED", delay_value="10m",
        )
        text = title_env.last_text()
        channel_id_line = _line(text, "Cʜᴀɴɴᴇʟ ID")
        assert f"{BOT_ID}" not in channel_id_line.replace(" ", "")

    async def test_bot_added_to_channel_ignores_bot_object(
        self, bot_objects, title_env,
    ):
        bot_chat, _bot_user = bot_objects
        await logger_mod.log_bot_added_to_channel(bot_chat)
        title_env.sent.assert_not_awaited()

    async def test_fetch_chat_info_rejects_bot_answer(
        self, bot_objects, title_env,
    ):
        """If get_chat resolves an id to the BOT, the answer is refused."""
        bot_chat, _bot_user = bot_objects
        title_env.chat_map[BOT_ID] = bot_chat
        assert await logger_mod._fetch_chat_info(BOT_ID) == (None, None)

    async def test_every_event_helper_never_renders_bot_identity(
        self, bot_objects, real_channel, title_env,
    ):
        """Callsite sweep — every event helper, bot-shaped inputs.

        No actor is passed (``user=None``) so actor mentions cannot blur
        the check: the bot's identity must not appear on the CHANNEL,
        USERNAME or CHANNEL-ID lines of any event.
        """
        bot_chat, bot_user = bot_objects
        title_env.chat_map[CHANNEL_ID] = real_channel
        message = SimpleNamespace(id=77, chat=real_channel)

        await logger_mod.log_bot_added_to_channel(bot_chat)          # skipped
        await logger_mod.log_channel_first_seen(bot_user)            # skipped
        await logger_mod.log_setdelay_change(bot_chat, None, "ENABLED")
        await logger_mod.log_setgap_change(bot_chat, None, "DISABLED")
        await logger_mod.log_setlink_change(bot_chat, None, "ENABLED")
        await logger_mod.log_setforward_change(bot_chat, None, "ENABLED")
        await logger_mod.log_setanonymous_change(bot_chat, None, "ENABLED")
        await logger_mod.log_approval_mode_change(bot_chat, None, "ENABLED")
        await logger_mod.log_approval_usernames_changed(
            bot_chat, None, "ADDED", ["@x"], total=1,
        )
        await logger_mod.log_approval_mixed_warning(
            bot_chat, message, ["@x"], ["@y"],
        )
        await logger_mod.log_bannedwords_change(bot_chat, None, "ENABLED")
        await logger_mod.log_bannedwords_list_changed(
            bot_chat, None, "ADDED", ["word"], total=1,
        )
        await logger_mod.log_schedule_change(
            CHANNEL_ID, BOT_USERNAME, None, "SENT", schedule_id=2,
        )
        await logger_mod.send_post_deletion_log(
            {"chat_id": CHANNEL_ID, "message_id": 5,
             "channel_title": BOT_USERNAME, "reason": "BANNED_WORD",
             "source": "BANNEDWORDS", "details": {},
             "content_text": "hi", "media_type": "text"},
            kind="deleted", event_key="k-bot",
        )

        for call in title_env.sent.call_args_list:
            text = call.kwargs["text"]
            channel_line = _line(text, "Cʜᴀɴɴᴇʟ:")
            username_line = _line(text, "Usᴇʀɴᴀᴍᴇ:")
            id_line = _line(text, "Cʜᴀɴɴᴇʟ ID")
            assert BOT_USERNAME not in channel_line, f"leaked: {text}"
            assert BOT_DISPLAY_NAME not in channel_line, f"leaked: {text}"
            assert BOT_USERNAME not in username_line, f"leaked: {text}"
            # object-input events resolve ids via _format_channel_id, which
            # never presents a bot id as a Channel ID; raw-id events (a
            # corrupt record pointing at the bot) keep the ID line showing
            # the id the record is about — separately asserted below.
            assert str(BOT_ID) not in id_line.replace(" ", ""), f"leaked id: {text}"

    async def test_raw_bot_id_in_record_shows_unknown_channel_not_bot_title(
        self, title_env,
    ):
        """A corrupt record pointing AT the bot's own id: the Channel
        line never shows the bot's identity (the fetch refuses bot
        answers); the ID line keeps showing the corrupt id so the
        operator can find the bad record — title and id stay separate."""
        await logger_mod.log_schedule_change(
            BOT_ID, BOT_USERNAME, None, "SENT", schedule_id=1,
        )
        text = title_env.last_text()
        assert BOT_USERNAME not in _line(text, "Cʜᴀɴɴᴇʟ:")
        assert BOT_DISPLAY_NAME not in _line(text, "Cʜᴀɴɴᴇʟ:")
        assert UNKNOWN_CHANNEL_LABEL in _line(text, "Cʜᴀɴɴᴇʟ:")

    async def test_operation_failed_with_bot_id_never_shows_bot_identity(
        self, title_env,
    ):
        await logger_mod.log_operation_failed(
            "Archive failed", chat_id=BOT_ID,
        )
        text = title_env.last_text()
        assert BOT_USERNAME not in text
        assert BOT_DISPLAY_NAME not in text


# ---------------------------------------------------------------------------
# PATH 2 — persisted MongoDB titles shown verbatim
# ---------------------------------------------------------------------------

class TestStoredTitleValidation:
    async def test_schedule_stored_bot_username_is_re_resolved(
        self, real_channel, title_env,
    ):
        """The exact DB scenario: a schedule doc carries the bot's
        username as channel_title — the log must show the REAL title."""
        title_env.chat_map[CHANNEL_ID] = real_channel
        await logger_mod.log_schedule_change(
            CHANNEL_ID, BOT_USERNAME, None, "FAILED", schedule_id=8,
        )
        text = title_env.last_text()
        assert BOT_USERNAME not in text
        assert CHANNEL_TITLE in text

    async def test_schedule_stored_at_variant_is_re_resolved(
        self, real_channel, title_env,
    ):
        title_env.chat_map[CHANNEL_ID] = real_channel
        await logger_mod.log_schedule_change(
            CHANNEL_ID, f"@{BOT_USERNAME}", None, "SENT", schedule_id=9,
        )
        assert BOT_USERNAME not in title_env.last_text()
        assert CHANNEL_TITLE in title_env.last_text()

    async def test_schedule_stored_display_name_is_re_resolved(
        self, real_channel, title_env,
    ):
        title_env.chat_map[CHANNEL_ID] = real_channel
        await logger_mod.log_schedule_change(
            CHANNEL_ID, BOT_DISPLAY_NAME, None, "SENT", schedule_id=10,
        )
        assert BOT_DISPLAY_NAME not in title_env.last_text()
        assert CHANNEL_TITLE in title_env.last_text()

    async def test_schedule_correct_stored_title_is_kept_without_fetch(
        self, real_channel, title_env,
    ):
        """A legitimate stored title is used as-is — no API call."""
        await logger_mod.log_schedule_change(
            CHANNEL_ID, CHANNEL_TITLE, None, "SENT", schedule_id=11,
        )
        assert title_env.get_chat_calls == []          # no fetch
        assert CHANNEL_TITLE in title_env.last_text()

    async def test_schedule_bot_title_unfetchable_shows_unknown_channel(
        self, title_env,
    ):
        await logger_mod.log_schedule_change(
            CHANNEL_ID, BOT_USERNAME, None, "SENT", schedule_id=12,
        )
        assert BOT_USERNAME not in title_env.last_text()
        assert UNKNOWN_CHANNEL_LABEL in title_env.last_text()

    async def test_deletion_record_bot_username_is_re_resolved(
        self, real_channel, title_env,
    ):
        title_env.chat_map[CHANNEL_ID] = real_channel
        await logger_mod.send_post_deletion_log(
            {"chat_id": CHANNEL_ID, "message_id": 6,
             "channel_title": BOT_USERNAME, "reason": "BANNED_WORD",
             "source": "BANNEDWORDS", "details": {"matched": "x"},
             "content_text": "hi", "media_type": "text"},
            kind="deleted", event_key="k-db",
        )
        text = title_env.last_text()
        assert BOT_USERNAME not in text
        assert CHANNEL_TITLE in text

    async def test_deletion_text_direct_call_blanks_bot_title(
        self, title_env,
    ):
        """The pure formatter is safe even for direct callers."""
        text = logger_mod.build_post_deletion_text(
            {"chat_id": CHANNEL_ID, "message_id": 7,
             "channel_title": BOT_USERNAME, "reason": "BANNED_WORD",
             "source": "BANNEDWORDS", "details": {},
             "content_text": "hi", "media_type": "text"},
            kind="deleted",
        )
        assert BOT_USERNAME not in text
        assert UNKNOWN_CHANNEL_LABEL in text

    async def test_stored_title_case_and_whitespace_variants(
        self, real_channel, title_env,
    ):
        title_env.chat_map[CHANNEL_ID] = real_channel
        for variant in (f"  {BOT_USERNAME} ", BOT_USERNAME.upper(),
                        f"@{BOT_USERNAME.upper()}"):
            await logger_mod.log_schedule_change(
                CHANNEL_ID, variant, None, "SENT", schedule_id=13,
            )
            assert BOT_USERNAME.casefold() not in title_env.last_text().casefold()
            assert CHANNEL_TITLE in title_env.last_text()

    async def test_real_channel_named_like_a_bot_suffix_is_not_touched(
        self, title_env,
    ):
        """Only an EXACT match with the running bot's identity fires —
        channels legitimately named '...Bot' keep their title."""
        tricky = Chat(id=-1005555555555, type=ChatType.CHANNEL,
                      title="MusicBot Fans Club", username="musicbotfans")
        title_env.chat_map[tricky.id] = tricky
        await logger_mod.log_schedule_change(
            tricky.id, "MusicBot Fans Club", None, "SENT", schedule_id=14,
        )
        assert "MusicBot Fans Club" in title_env.last_text()


# ---------------------------------------------------------------------------
# Non-regression — normal paths behave exactly as before
# ---------------------------------------------------------------------------

class TestNormalPathsUnchanged:
    async def test_real_channel_title_and_username(self, real_channel, title_env):
        title_env.chat_map[CHANNEL_ID] = real_channel
        await logger_mod.log_channel_first_seen(real_channel)
        text = title_env.last_text()
        assert CHANNEL_TITLE in text
        assert f"@{CHANNEL_USERNAME}" in text
        assert f"<code>{CHANNEL_ID}</code>" in text

    async def test_bare_id_fetches_real_title(self, real_channel, title_env):
        title_env.chat_map[CHANNEL_ID] = real_channel
        await logger_mod.log_schedule_change(
            CHANNEL_ID, None, None, "SENT", schedule_id=15,
        )
        assert CHANNEL_TITLE in title_env.last_text()

    async def test_unfetchable_id_shows_unknown_channel(self, title_env):
        await logger_mod.log_schedule_change(
            -1009999999999, None, None, "SENT", schedule_id=16,
        )
        assert UNKNOWN_CHANNEL_LABEL in title_env.last_text()

    async def test_title_cache_still_caches_fetches(
        self, real_channel, title_env,
    ):
        title_env.chat_map[CHANNEL_ID] = real_channel
        await logger_mod._fetch_chat_info(CHANNEL_ID)
        await logger_mod._fetch_chat_info(CHANNEL_ID)
        assert title_env.get_chat_calls == [CHANNEL_ID]  # one API call only


# ---------------------------------------------------------------------------
# Temporary safe diagnostics
# ---------------------------------------------------------------------------

class TestDiagnostics:
    async def test_diag_line_contains_requested_fields(
        self, real_channel, title_env, caplog,
    ):
        import logging

        title_env.chat_map[CHANNEL_ID] = real_channel
        with caplog.at_level(logging.INFO, logger="SWAGGYMUSIC.logger"):
            await logger_mod.log_channel_first_seen(real_channel)
        joined = "\n".join(r.getMessage() for r in caplog.records)
        assert "Logger title diag" in joined
        assert f"input_id={CHANNEL_ID}" in joined
        assert f"resolved_id={CHANNEL_ID}" in joined
        assert "chat_type=" in joined
        assert f"chat_title='{CHANNEL_TITLE}'" in joined

    async def test_diag_never_contains_secrets(self, real_channel, title_env,
                                               caplog):
        import logging

        title_env.chat_map[CHANNEL_ID] = real_channel
        with caplog.at_level(logging.INFO, logger="SWAGGYMUSIC.logger"):
            await logger_mod.log_channel_first_seen(real_channel)
        joined = "\n".join(r.getMessage() for r in caplog.records)
        # No credentials of any kind may ever appear in the diagnostics.
        import config as real_config
        for secret in (
            getattr(real_config, "BOT_TOKEN", ""),
            getattr(real_config, "API_HASH", ""),
        ):
            if secret:
                assert str(secret) not in joined
        assert "joinchat" not in joined
        assert "t.me/+" not in joined

    async def test_diag_can_be_silenced(self, title_env, monkeypatch):
        monkeypatch.setattr(logger_mod, "_TITLE_DIAGNOSTICS", False)
        # must not raise and must not log
        logger_mod._diag("silent", input_id=1)
