"""Shared channel-input parsing — ONE mechanism for every feature.

=====================================================================
 WHAT THIS MODULE DOES NOW
=====================================================================

Every channel-specific feature (/setgap, /setdelay, /setlink,
/setforward, /setanonymous, /bannedwords, /approvalmode, /createpost,
/Schedule …) asks the user for a channel in its private-chat wizard.
The user must send ONLY the numeric Telegram Channel ID (for example
``-100123456789``).

This module is the SINGLE parser all of those wizards share:

  * ``parse_channel_input``      — pure, no I/O: accepts ONLY a numeric
    Channel ID and rejects everything else;
  * ``resolve_channel_input``    — returns ``(chat_id, None)`` for a
    valid numeric ID (no Telegram call is needed — the numeric ID IS
    the channel id);
  * ``CHANNEL_INPUT_PROMPT``     — the exact UI text every wizard shows
    when it asks for a channel;
  * ``ChannelResolutionError``   — one failure type carrying a clear,
    user-facing HTML message (``.user_message``) and a machine code
    (``.code``) for logging.

=====================================================================
 WHAT INPUT IS ACCEPTED / REJECTED
=====================================================================

  * ``-100123456789``   → accepted → kind ``id`` (int).  The feature's
    own ``verify_channel_admin`` / ``_check_channel`` already checks
    bot access + permissions and keeps its existing behaviour and
    messages.
  * ``@channelname`` / ``channelname`` / ``https://t.me/…`` links /
    private or approval invite links (``t.me/+hash``,
    ``t.me/joinchat/…``, ``tg://join?invite=…``) / any other text →
    REJECTED with a clear error asking for the numeric Channel ID.

Channel management itself is unchanged: after the ID is accepted, each
feature continues its original workflow (bot access + admin-permission
verification, menus, settings, logging).  To manage a channel the user
does not know the ID of, they add the bot to the channel as an
administrator and use the feature's command from within the channel.

Feature-specific logic (settings, verification, menus, logging) is
NOT touched: a feature calls ``resolve_channel_input`` in place of its
old ``int(raw)`` line and otherwise continues its original workflow.
"""

import re
from typing import Any, Tuple

from .text_style import small_caps, SYM_CONFIG  # noqa: F401  (SYM_CONFIG: UI symbol vocabulary)

# ---------------------------------------------------------------------------
# The prompt shown wherever a channel is requested (exact UI text)
# ---------------------------------------------------------------------------

CHANNEL_INPUT_PROMPT = (
    SYM_CONFIG + " " + small_caps("Setdelay Configuration") + "\n\n"
    + small_caps("Please enter the Channel ID you want to manage.") + "\n\n"
    + small_caps("Example:") + "\n"
    "-100123456789\n\n"
    + small_caps(
        "Note: If you don't know your Channel ID, simply add this bot to "
        "your channel as an administrator. You can then manage your channel "
        "directly by using the command mentioned above from within your "
        "channel."
    )
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class ChannelResolutionError(Exception):
    """A channel input could not be parsed.

    ``user_message`` is a ready-to-send HTML string for the user;
    ``code`` is a stable machine identifier (``"invalid_input"``) for
    logging and tests.  Never carries secrets.
    """

    def __init__(self, user_message: str, *, code: str = "invalid_input",
                 cause: Any = None) -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.code = code
        self.cause = cause


_INVALID_INPUT_TEXT = (
    "× <b>" + small_caps("Invalid Channel ID") + ".</b>\n\n"
    + small_caps("Please send only the numeric <b>Channel ID</b> of the channel — "
    "for example <code>-100123456789</code>.") + "\n\n"
    + small_caps("Links (t.me), @usernames and invite links are not accepted here.") + "\n\n"
    + small_caps("If you don't know your Channel ID, add this bot to your channel as "
    "an administrator and manage the channel directly with the command "
    "from within the channel.")
)


def _invalid() -> ChannelResolutionError:
    return ChannelResolutionError(_INVALID_INPUT_TEXT, code="invalid_input")


# ---------------------------------------------------------------------------
# Pure parsing (no Telegram I/O)
# ---------------------------------------------------------------------------

# A Telegram channel/user id: an ASCII integer, optional minus, ≤15 digits.
# (int() alone would also accept "1_000", "+5", "٣٣٣" and other spellings
# that are NOT Telegram ids — mirroring utils/user_resolution.py's strict
# parse.)
_ID_RE = re.compile(r"^-?[0-9]{1,15}$")

# Parsed input: ("id", int) — the only accepted form.
_Parsed = Tuple[str, int]


def parse_channel_input(raw: Any) -> _Parsed:
    """Classify raw user input WITHOUT any Telegram call.  Raises
    :class:`ChannelResolutionError` (code ``invalid_input``) for
    anything that is not a numeric Channel ID.

    Accepted form:

    * numeric Channel ID: ``-100123456789`` (also plain ``-123…``)

    Rejected forms (each gets the same clear error asking for the
    numeric Channel ID):

    * ``@username`` and bare usernames
    * ``https://t.me/…`` public links
    * private / approval invite links (``t.me/+hash``,
      ``t.me/joinchat/hash``, ``tg://join?invite=hash``, ``+hash``)
    * any other text
    """
    text = str(raw or "").strip()
    if not text:
        raise _invalid()

    # Numeric Channel ID — the ONLY accepted form.  No API call is
    # needed to know it: the numeric id IS the channel id.
    if _ID_RE.match(text):
        return "id", int(text)

    # Everything else — links, usernames, invite hashes, words,
    # garbage — is rejected with one clear, actionable error.
    raise _invalid()


# ---------------------------------------------------------------------------
# Resolution (the numeric id needs no Telegram I/O)
# ---------------------------------------------------------------------------

async def resolve_channel_input(
    raw: Any,
    *,
    app_client: Any = None,
) -> Tuple[int, None]:
    """Parse the user's input and return the channel id.

    Returns ``(chat_id, None)``.  ``chat`` is always ``None``: a pure
    numeric id carries no chat object, and the feature's own
    verification fetches it as before.

    Raises :class:`ChannelResolutionError` with a clear, user-facing
    ``.user_message`` when the input is not a numeric Channel ID
    (links, @usernames, invite links and any other text are rejected).

    Access + admin-permission checks stay with each feature's existing
    ``verify_channel_admin`` (unchanged messages and behaviour).
    """
    kind, value = parse_channel_input(raw)  # raises invalid_input

    # ``kind`` is always "id" here: nothing to resolve — the numeric id
    # IS the channel id.  Access and permission checks belong to the
    # feature's own verifier.
    return int(value), None


__all__ = [
    "CHANNEL_INPUT_PROMPT",
    "ChannelResolutionError",
    "parse_channel_input",
    "resolve_channel_input",
]
