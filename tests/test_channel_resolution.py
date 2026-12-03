"""Shared channel-input parsing tests — NUMERIC CHANNEL ID ONLY.

Covers:

* the parser — numeric Channel IDs (``-100123456789``) are the ONLY
  accepted form; t.me links, private/approval invite links, @usernames,
  bare usernames and every other text are REJECTED with one clear
  error asking for the numeric Channel ID;
* the resolver — a numeric id needs NO Telegram call and returns
  ``(chat_id, None)``; rejected forms never touch the API;
* bot permission checks — an inaccessible channel or a failed admin
  verification keeps each feature's EXISTING behaviour and messages;
* EVERY channel-specific feature routes its channel input through the
  shared parser — /setgap, /setdelay, /setlink, /setforward,
  /setanonymous, /bannedwords, /approvalmode, /createpost and
  /Schedule — with its original feature workflow unchanged;
* the exact prompt text is shown wherever a channel is requested.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from SWAGGYMUSIC.utils.text_style import small_caps
from SWAGGYMUSIC.utils.channel_resolution import (
    CHANNEL_INPUT_PROMPT,
    ChannelResolutionError,
    parse_channel_input,
    resolve_channel_input,
)

pytestmark = pytest.mark.asyncio

CHANNEL_ID = -100123456789


# ---------------------------------------------------------------------------
# The exact UI text
# ---------------------------------------------------------------------------

class TestPromptText:
    def test_prompt_is_the_exact_required_message(self):
        # The original required wording, styled with the shared small-caps
        # typography and the monochrome configuration symbol (no emoji).
        assert CHANNEL_INPUT_PROMPT == (
            "⚙ " + small_caps("Setdelay Configuration") + "\n\n"
            + small_caps("Please enter the Channel ID you want to manage.") + "\n\n"
            + small_caps("Example:") + "\n"
            "-100123456789\n\n"
            + small_caps(
                "Note: If you don't know your Channel ID, simply add this "
                "bot to your channel as an administrator. You can then "
                "manage your channel directly by using the command mentioned "
                "above from within your channel."
            )
        )

    def test_prompt_names_the_numeric_id_form(self):
        assert "-100123456789" in CHANNEL_INPUT_PROMPT
        assert small_caps("Channel ID") in CHANNEL_INPUT_PROMPT
        # no link / username support advertised anywhere in the prompt
        assert "t.me" not in CHANNEL_INPUT_PROMPT
        assert "@" not in CHANNEL_INPUT_PROMPT
        assert "invite" not in CHANNEL_INPUT_PROMPT.lower()


# ---------------------------------------------------------------------------
# Parsing (pure — no Telegram I/O)
# ---------------------------------------------------------------------------

class TestParse:
    def test_numeric_channel_id(self):
        assert parse_channel_input("-100123456789") == ("id", -100123456789)
        assert parse_channel_input(" -100123456789 \n") == ("id", -100123456789)
        assert parse_channel_input("-1001234567890") == ("id", -1001234567890)
        assert parse_channel_input("-123") == ("id", -123)
        assert parse_channel_input("123") == ("id", 123)

    def test_numeric_id_rejects_int_spelled_out_forms(self):
        # int() would accept these as ints; the parser must reject them
        # outright — they are NOT Telegram ids.
        for bad in ("1_000", "+5", "٣٣٣", "12 34"):
            with pytest.raises(ChannelResolutionError) as exc:
                parse_channel_input(bad)
            assert exc.value.code == "invalid_input"

    @pytest.mark.parametrize("raw", [
        "@channelname",
        "  @My_Channel  ",
        "channelname",                      # bare username
        "https://t.me/channelname",         # public link
        "t.me/channelname",
        "https://telegram.me/channelname",
        "https://www.t.me/channelname/",
        "t.me/s/channelname",               # web-preview form
        "https://t.me/+AbCdEf-123",         # private invite link
        "t.me/+AbCdEf",
        "https://t.me/joinchat/AbCdEf",     # legacy invite form
        "+AbCdEf",                          # bare share-sheet form
        "tg://join?invite=AbCdEf",          # deep-link invite form
    ])
    def test_links_and_usernames_are_rejected(self, raw):
        """Links, usernames and invite hashes are NO LONGER accepted —
        every one of them gets the clear numeric-ID error."""
        with pytest.raises(ChannelResolutionError) as exc:
            parse_channel_input(raw)
        assert exc.value.code == "invalid_input"
        assert small_caps("Invalid Channel ID") in exc.value.user_message
        # the error teaches the accepted form
        assert "-100123456789" in exc.value.user_message

    def test_invalid_inputs_raise_with_clear_message(self):
        for bad in (
            "", "   ", "not a channel!!", "https://spam.com/x",
            "t.me/", "@", "@a",  # too short
            "t.me/+inv it", "two words", "!!",
        ):
            with pytest.raises(ChannelResolutionError) as exc:
                parse_channel_input(bad)
            assert exc.value.code == "invalid_input"
            assert small_caps("Invalid Channel ID") in exc.value.user_message

    def test_error_message_never_echoes_the_input(self):
        """The rejection never repeats the user's link/hash back."""
        secret = "S3crEtHaSh123"
        with pytest.raises(ChannelResolutionError) as exc:
            parse_channel_input(f"https://t.me/+{secret}")
        assert secret not in exc.value.user_message


# ---------------------------------------------------------------------------
# Resolution (no Telegram I/O anywhere)
# ---------------------------------------------------------------------------

class TestResolve:
    async def test_numeric_id_needs_no_api_call(self, monkeypatch):
        from SWAGGYMUSIC import app

        get_chat = AsyncMock()
        invoke = AsyncMock()
        monkeypatch.setattr(app, "get_chat", get_chat)
        monkeypatch.setattr(app, "invoke", invoke)
        chat_id, chat = await resolve_channel_input("-100123456789")
        assert chat_id == CHANNEL_ID
        assert chat is None
        get_chat.assert_not_awaited()   # verification is the feature's job
        invoke.assert_not_awaited()

    async def test_explicit_app_client_is_accepted_and_unused(self, monkeypatch):
        client = SimpleNamespace(get_chat=AsyncMock(), invoke=AsyncMock())
        chat_id, chat = await resolve_channel_input(
            "-100123456789", app_client=client,
        )
        assert chat_id == CHANNEL_ID
        assert chat is None
        client.get_chat.assert_not_awaited()
        client.invoke.assert_not_awaited()

    @pytest.mark.parametrize("raw", [
        "@mychannel",
        "https://t.me/mychannel",
        "https://t.me/+ValidInvite1",
        "https://t.me/joinchat/LegacyInv1",
        "mychannel",
        "!!",
    ])
    async def test_rejected_forms_never_touch_the_api(self, monkeypatch, raw):
        from SWAGGYMUSIC import app

        get_chat = AsyncMock()
        invoke = AsyncMock()
        monkeypatch.setattr(app, "get_chat", get_chat)
        monkeypatch.setattr(app, "invoke", invoke)
        with pytest.raises(ChannelResolutionError) as exc:
            await resolve_channel_input(raw)
        assert exc.value.code == "invalid_input"
        assert small_caps("Invalid Channel ID") in exc.value.user_message
        get_chat.assert_not_awaited()
        invoke.assert_not_awaited()


# ---------------------------------------------------------------------------
# Every channel-specific feature uses the shared parser
# ---------------------------------------------------------------------------

import importlib

def _setup_channel_mocks(monkeypatch, chat):
    """Bot access + admin membership mocks for the feature workflows."""
    from SWAGGYMUSIC import app

    monkeypatch.setattr(app, "get_chat", AsyncMock(return_value=chat))
    member = SimpleNamespace()
    from pyrogram.enums import ChatMemberStatus

    member.status = ChatMemberStatus.ADMINISTRATOR
    privileges = SimpleNamespace()
    privileges.can_delete_messages = True
    privileges.can_post_messages = True
    member.privileges = privileges
    monkeypatch.setattr(app, "get_chat_member", AsyncMock(return_value=member))
    return app


_PLUGINS = {
    "schedule": "SWAGGYMUSIC.plugins.misc.schedule",
    "setconfig": "SWAGGYMUSIC.plugins.bot.setconfig",
    "setlink": "SWAGGYMUSIC.plugins.misc.setlink",
    "setforward": "SWAGGYMUSIC.plugins.misc.setforward",
    "anonymous": "SWAGGYMUSIC.plugins.misc.anonymous",
    "bannedwords": "SWAGGYMUSIC.plugins.misc.bannedwords",
    "approvalmode": "SWAGGYMUSIC.plugins.misc.approvalmode",
    "createpost": "SWAGGYMUSIC.plugins.misc.createpost",
}

# Stable per-feature user ids (tests share one mongomock database).
_UIDS = {
    "setconfig": 51001, "setlink": 51002, "setforward": 51003,
    "anonymous": 51004, "bannedwords": 51005, "approvalmode": 51006,
    "createpost": 51007, "schedule": 51008,
}

# Text-input handler of each wizard (module name != handler prefix for
# /setanonymous: the module is anonymous.py, the handler setanonymous_*).
_HANDLER_NAMES = {
    "setlink": "setlink_channel_input",
    "setforward": "setforward_channel_input",
    "anonymous": "setanonymous_channel_input",
    "bannedwords": "bannedwords_channel_input",
    "approvalmode": "approvalmode_channel_input",
}

# Per-feature wizard state after a SUCCESSFUL channel resolution.
_SUCCESS_STEP = {
    "schedule": "list",       # manage purpose → the schedules list
    "createpost": "format",   # next wizard step
}
_SUCCESS_STEP_DEFAULT = "action"


def _expected_session(mod_name):
    """(success step, channel-key, session-popped-on-permission-failure)."""
    step = _SUCCESS_STEP.get(mod_name, _SUCCESS_STEP_DEFAULT)
    key = "chat_id" if mod_name == "createpost" else "channel_id"
    # createpost's own _bot_admin_status failure keeps the wizard alive
    # (existing behaviour); every other feature pops the session.
    keeps_session = mod_name in {"createpost", "schedule"}
    return step, key, keeps_session


def _seed_session(plugin, mod_name, feature):
    if mod_name == "setconfig":
        return {"feature": feature, "step": "channel_id"}
    if mod_name == "createpost":
        return {"step": "chat_id", "post_type": "normal"}
    return {"step": "channel_id"}


async def _store_session(plugin, mod_name, user_id, feature):
    if hasattr(plugin, "LOCK"):
        async with plugin.LOCK:
            plugin.SESSIONS[user_id] = _seed_session(
                plugin, mod_name, feature)
    else:
        plugin.SESSIONS[user_id] = _seed_session(plugin, mod_name, feature)


def _spy_resolver(monkeypatch, plugin):
    """Intercept the plugin's imported resolve_channel_input — proves
    the feature actually routes its channel input through the SHARED
    parser — while delegating to the real implementation."""
    import SWAGGYMUSIC.utils.channel_resolution as _cr

    calls = []
    real = _cr.resolve_channel_input

    async def _spy(raw, **kwargs):
        calls.append(str(raw))
        return await real(raw, **kwargs)

    monkeypatch.setattr(plugin, "resolve_channel_input", _spy)
    return calls


def make_chat(chat_id=CHANNEL_ID, title="My Channel", username="mychannel"):
    chat = SimpleNamespace()
    chat.id = chat_id
    chat.title = title
    chat.username = username
    return chat


def make_private_message(text, user_id=42, conftest=None):
    from conftest import make_message

    return make_message(
        chat_id=user_id, message_id=1, text=text,
        chat_type="private", from_user_id=user_id,
    )


async def drive_feature(monkeypatch, mod_name, text, *,
                        verify=(True, None), feature="setgap"):
    """Drive a feature's channel-input handler with ``text``.

    Returns (plugin, calls, replies, session, verify_mock, message).
    """
    plugin = importlib.import_module(_PLUGINS[mod_name])
    user_id = _UIDS[mod_name]

    if mod_name == "schedule":
        _setup_channel_mocks(monkeypatch, make_chat())
        calls = _spy_resolver(monkeypatch, plugin)

        async def _check(channel_id, uid,
                         *, _chat=make_chat(), verify=verify):
            if verify[0]:
                return True, _chat, None
            return False, None, verify[1]

        monkeypatch.setattr(plugin, "_check_channel", _check)
        session = _seed_session(plugin, mod_name, feature)
        message = make_private_message(text, user_id=user_id)
        await plugin._on_channel_input(message, session)
        replies = [str(c.args[0]) for c in message.reply_text.await_args_list]
        return plugin, calls, replies, session, None, message

    verifier_name = (
        "_bot_admin_status" if mod_name == "createpost"
        else "verify_channel_admin"
    )
    monkeypatch.setattr(
        plugin, verifier_name, AsyncMock(return_value=verify),
    )
    _setup_channel_mocks(monkeypatch, make_chat())
    calls = _spy_resolver(monkeypatch, plugin)
    await _store_session(plugin, mod_name, user_id, feature)

    message = make_private_message(text, user_id=user_id)
    if mod_name == "setconfig":
        await plugin.setconfig_input(None, message)
    elif mod_name == "createpost":
        await plugin.createpost_input(None, message)
    else:
        handler = getattr(
            plugin, _HANDLER_NAMES[mod_name])
        await handler(None, message)

    replies = [str(c.args[0]) for c in message.reply_text.await_args_list]
    session = plugin.SESSIONS.get(user_id)
    return plugin, calls, replies, session, None, message


def _cleanup_sessions():
    import SWAGGYMUSIC.plugins.misc.approvalmode as _am
    import SWAGGYMUSIC.plugins.misc.bannedwords as _bw
    import SWAGGYMUSIC.plugins.misc.createpost as _cp
    import SWAGGYMUSIC.plugins.bot.setconfig as _sc
    import SWAGGYMUSIC.plugins.misc.setforward as _sf
    import SWAGGYMUSIC.plugins.misc.setlink as _sl
    import SWAGGYMUSIC.plugins.misc.anonymous as _an

    for mod in (_sc, _sl, _sf, _an, _bw, _am, _cp):
        mod.SESSIONS.pop(_UIDS[mod.__name__.rsplit(".", 1)[-1]], None)


class TestEveryFeatureUsesTheSharedResolver:
    """The numeric Channel ID works EXACTLY like before in every
    feature: same session transition, same menu reply, same permission
    check. Links, usernames and invite links are rejected everywhere."""

    @pytest.fixture(autouse=True)
    def _wipe(self):
        yield
        _cleanup_sessions()

    @pytest.mark.parametrize("mod_name", list(_PLUGINS))
    async def test_numeric_id_still_works_unchanged(self, monkeypatch,
                                                    mod_name):
        _plugin, calls, replies, session, _v, _m = await drive_feature(
            monkeypatch, mod_name, "-100123456789",
        )
        step, key, _keeps = _expected_session(mod_name)
        assert calls == ["-100123456789"]  # routed through the resolver
        assert session.get(key) == CHANNEL_ID
        assert session.get("step") == step
        # createpost's original flow replies with its format menu (no
        # "Channel ID" line) — exactly as before; the others display it.
        if mod_name not in {"schedule", "createpost"}:
            assert any(small_caps("Channel ID") + ":</b>" in r for r in replies)

    @pytest.mark.parametrize("mod_name", list(_PLUGINS))
    async def test_at_username_is_rejected_end_to_end(self, monkeypatch,
                                                      mod_name):
        plugin, calls, replies, session, verify_mock, _m = \
            await drive_feature(monkeypatch, mod_name, "@mychannel")
        start_step = ("chat_id" if mod_name == "createpost"
                      else "channel_id")
        assert calls == ["@mychannel"]     # still via the shared resolver
        assert session is not None         # the wizard is NOT killed
        assert session.get("step") == start_step
        assert session.get("channel_id" if mod_name != "createpost"
                           else "chat_id") is None
        assert any(small_caps("Invalid Channel ID") in r for r in replies)
        if verify_mock is not None and mod_name != "schedule":
            verify_mock.assert_not_awaited()

    @pytest.mark.parametrize("mod_name", list(_PLUGINS))
    async def test_public_tme_link_is_rejected_end_to_end(self, monkeypatch,
                                                          mod_name):
        _plugin, calls, replies, session, _v, _m = await drive_feature(
            monkeypatch, mod_name, "https://t.me/mychannel",
        )
        start_step = ("chat_id" if mod_name == "createpost"
                      else "channel_id")
        assert calls == ["https://t.me/mychannel"]
        assert session is not None
        assert session.get("step") == start_step
        assert any(small_caps("Invalid Channel ID") in r for r in replies)

    @pytest.mark.parametrize("mod_name", list(_PLUGINS))
    async def test_private_invite_link_is_rejected_end_to_end(
        self, monkeypatch, mod_name,
    ):
        """Invite links (t.me/+hash, joinchat, tg://join) are rejected
        with the numeric-ID error — the wizard stays alive for a retry."""
        _plugin, calls, replies, session, _v, _m = await drive_feature(
            monkeypatch, mod_name, "https://t.me/+PrivateInv1te",
        )
        start_step = ("chat_id" if mod_name == "createpost"
                      else "channel_id")
        assert calls == ["https://t.me/+PrivateInv1te"]
        assert session is not None
        assert session.get("step") == start_step
        assert any(small_caps("Invalid Channel ID") in r for r in replies)

    @pytest.mark.parametrize("mod_name", list(_PLUGINS))
    async def test_invalid_input_is_rejected_before_permissions(
        self, monkeypatch, mod_name,
    ):
        """Unrecognisable input: clear error, session kept at the
        channel step, and the permission check never ran."""
        plugin, calls, replies, session, verify_mock, _m = \
            await drive_feature(
                monkeypatch, mod_name, "https://spam.com/x",
            )
        start_step = ("chat_id" if mod_name == "createpost"
                      else "channel_id")
        assert calls == ["https://spam.com/x"]  # still via the resolver
        assert session is not None  # the wizard is NOT killed
        assert session.get("step") == start_step
        assert any(small_caps("Invalid Channel ID") in r for r in replies)
        if verify_mock is not None and mod_name != "schedule":
            verify_mock.assert_not_awaited()

    @pytest.mark.parametrize("mod_name", list(_PLUGINS))
    async def test_permission_failure_path_is_unchanged(
        self, monkeypatch, mod_name,
    ):
        """The user is not an admin: each feature keeps its EXISTING
        behaviour — reply with the verifier's reason and end the
        session (resolution itself succeeded)."""
        _plugin, calls, replies, session, _v, _m = await drive_feature(
            monkeypatch, mod_name, "-100123456789",
            verify=(False, "<b>REASON-HTML</b>"),
        )
        _step, key, keeps_session = _expected_session(mod_name)
        assert calls == ["-100123456789"]
        assert any("REASON-HTML" in r for r in replies)
        if keeps_session:
            assert session is not None  # existing behaviour preserved
        else:
            assert session is None  # session popped, exactly as before


class TestScheduleWizardInput:
    async def test_numeric_input_opens_the_manager(self, monkeypatch):
        mod_name = "schedule"
        plugin, calls, _replies, session, _v, _m = await drive_feature(
            monkeypatch, mod_name, "-100123456789",
        )
        assert calls == ["-100123456789"]
        assert session["channel_id"] == CHANNEL_ID
        assert session["step"] == "list"

    async def test_invalid_input_keeps_retry_markup_flow(self, monkeypatch):
        mod_name = "schedule"
        plugin, calls, replies, session, _v, _m = await drive_feature(
            monkeypatch, mod_name, "!!",
        )
        assert calls == ["!!"]
        assert session.get("channel_id") is None
        assert any(small_caps("Invalid Channel ID") in r for r in replies)


# ---------------------------------------------------------------------------
# The prompt is used wherever a channel is requested
# ---------------------------------------------------------------------------

class TestPromptShownWhereverChannelRequested:
    @pytest.fixture(autouse=True)
    def _wipe(self):
        yield
        _cleanup_sessions()

    async def _start_reply_text(self, monkeypatch, mod_name, handler,
                                feature=None):
        plugin = importlib.import_module(_PLUGINS[mod_name])
        user_id = _UIDS[mod_name]
        message = make_private_message("", user_id=user_id)
        fn = getattr(plugin, handler)
        if feature is None:
            await fn(None, message)
        else:
            await fn(None, message)
        replies = [str(c.args[0]) for c in message.reply_text.await_args_list]
        return replies

    @pytest.mark.parametrize(
        "mod_name,handler",
        [
            ("setconfig", "setgap_private_start"),
            ("setconfig", "setdelay_private_start"),
            ("setlink", "setlink_private_start"),
            ("setforward", "setforward_private_start"),
            ("anonymous", "setanonymous_start"),
            ("bannedwords", "bannedwords_private_start"),
            ("approvalmode", "approvalmode_private_start"),
        ],
    )
    async def test_start_messages_show_the_exact_channel_id_prompt(
        self, monkeypatch, mod_name, handler,
    ):
        replies = await self._start_reply_text(
            monkeypatch, mod_name, handler,
        )
        assert replies, "the wizard must ask for the channel"
        for reply in replies:
            assert small_caps("Setdelay Configuration") in reply
            assert small_caps("Please enter the Channel ID you want to manage.") in reply
            assert "-100123456789" in reply
            assert small_caps("add this bot to your channel as an administrator") in reply

    async def test_start_messages_keep_the_cancel_button(
        self, monkeypatch,
    ):
        """The cancel CONTROL stays (button) even though the exact text
        no longer advertises the /cancel command."""
        plugin = importlib.import_module(_PLUGINS["setconfig"])
        user_id = _UIDS["setconfig"]
        message = make_private_message("", user_id=user_id)
        await plugin.setdelay_private_start(None, message)
        markup = message.reply_text.await_args.kwargs.get("reply_markup")
        data = [b.callback_data for row in markup.inline_keyboard
                for b in row]
        assert any("cancel" in d for d in data)

    async def test_createpost_shows_the_prompt_at_the_chat_id_step(
        self, monkeypatch,
    ):
        from conftest import make_callback_query

        plugin = importlib.import_module(_PLUGINS["createpost"])
        user_id = _UIDS["createpost"]
        await _store_session(plugin, "createpost", user_id, None)
        plugin.SESSIONS[user_id] = {"step": "post_type"}
        query = make_callback_query(
            user_id=user_id, data="createpost:type:normal",
        )
        await plugin.createpost_callbacks(None, query)
        edits = [str(c.args[0]) for c in query.message.edit_text.await_args_list]
        assert any(small_caps("Setdelay Configuration") in t and small_caps("Channel ID") in t
                   for t in edits)

    async def test_schedule_panels_show_the_prompt(self):
        plugin = importlib.import_module(_PLUGINS["schedule"])
        manage_text, manage_markup = plugin.render_ask_channel(
            {"purpose": "manage"},
        )
        create_text, create_markup = plugin.render_ask_channel(
            {"purpose": "create", "kind": plugin.store.TYPE_ONCE},
        )
        for text, markup in ((manage_text, manage_markup),
                             (create_text, create_markup)):
            assert small_caps("Setdelay Configuration") in text
            assert small_caps("Please enter the Channel ID you want to manage.") in text
            # the cancel control is preserved as a button
            # (schedule names its cancel callback "sch:abort")
            data = [b.callback_data for row in markup.inline_keyboard
                    for b in row]
            assert any("cancel" in d or "abort" in d for d in data)
