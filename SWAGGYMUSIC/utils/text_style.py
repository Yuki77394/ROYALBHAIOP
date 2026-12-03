"""Shared text styling for bot UI text — the ONE small-caps helper and
the ONE symbol vocabulary.

Every module that renders small-caps headings/labels/buttons (the
centralized logger, the wizards, the schedule UI) must use
:func:`small_caps` and the symbol constants from here instead of
keeping private translation tables or emoji, so the style stays
identical everywhere and dynamic content is never converted by
accident.

``small_caps`` converts ONLY ASCII lowercase letters into the Unicode
small-capital forms.  HTML tags (``<b>`` … ``</b>``) and HTML entities
(``&lt;``, ``&amp;`` …) are detected and left EXACTLY as they were, so
Telegram parse-mode markup is never corrupted.  Digits, punctuation,
symbols, other scripts and any user-provided content passed through it
keep their exact characters.

Design language (project-wide):
  * ZERO emoji in bot-generated interface text.
  * Monochrome, text-compatible symbols only (see SYM_* constants).
  * All static labels, headings and button labels use Unicode small
    caps via :func:`small_caps`.
  * Dynamic values (usernames, IDs, URLs, user text) are NEVER
    converted — pass them around :func:`small_caps`, never through it.
"""

import re

# Unicode has NO small-capital "s" and "x" — those letters intentionally
# stay as they are (the same convention the rest of the UI already uses).
SMALL_CAPS_TABLE = str.maketrans({
    "a": "ᴀ", "b": "ʙ", "c": "ᴄ", "d": "ᴅ", "e": "ᴇ",
    "f": "ғ", "g": "ɢ", "h": "ʜ", "i": "ɪ", "j": "ᴊ",
    "k": "ᴋ", "l": "ʟ", "m": "ᴍ", "n": "ɴ", "o": "ᴏ",
    "p": "ᴘ", "q": "ǫ", "r": "ʀ", "t": "ᴛ", "u": "ᴜ",
    "v": "ᴠ", "w": "ᴡ", "y": "ʏ", "z": "ᴢ",
})

# HTML <code>/<pre> blocks are protected WHOLE (tags + content): their
# text is meant to be copied exactly (commands, IDs, formats).  HTML tags
# and HTML entities are protected byte-identical; only the plain text
# between them is converted.
_CODE_BLOCK_RE = re.compile(r"(<(?:code|pre)>.*?</(?:code|pre)>)", re.IGNORECASE | re.DOTALL)
_TAG_OR_ENTITY_RE = re.compile(r"(<[^<>]*>|&[A-Za-z#][A-Za-z0-9]{0,9};)")


def small_caps(text: str) -> str:
    """Small-caps styling for STATIC bot text (headings, labels, buttons).

    Only ASCII lowercase letters are translated; everything else —
    digits, punctuation, symbols, uppercase letters, HTML tags, HTML
    entities, <code>/<pre> block content, user-provided values — passes
    through unchanged.  Never raises; non-string input is stringified.
    """
    try:
        s = str(text)
        if not s:
            return s
        out = []
        for block in _CODE_BLOCK_RE.split(s):
            if not block:
                continue
            if _CODE_BLOCK_RE.fullmatch(block):
                out.append(block)  # <code>/<pre> block — byte-identical
                continue
            for part in _TAG_OR_ENTITY_RE.split(block):
                if not part:
                    continue
                if _TAG_OR_ENTITY_RE.fullmatch(part):
                    out.append(part)  # tag / entity — byte-identical
                else:
                    out.append(part.translate(SMALL_CAPS_TABLE))
        return "".join(out)
    except Exception:
        return str(text)


# ---------------------------------------------------------------------------
# Symbol vocabulary — the ONE set of monochrome UI symbols.
# Text-compatible glyphs only; no emoji, no colour, no variation selectors.
# ---------------------------------------------------------------------------

SYM_SECTION = "❖"    # main section / panel title
SYM_SUB = "◆"        # subsection / primary item
SYM_ITEM = "◇"       # secondary item / menu option
SYM_SEPARATOR = "━"  # horizontal rule
SYM_BACK = "‹"       # back
SYM_NEXT = "›"       # forward / next / retry
SYM_ON = "✓"         # enabled / active / success / kept
SYM_OFF = "×"        # disabled / inactive / cancel / error / removed
SYM_ADD = "+"        # add
SYM_REMOVE = "−"     # remove
SYM_INFO = "i"       # information
SYM_WARN = "!"       # warning
SYM_LIST = "≡"       # list / view list / manage
SYM_CONFIG = "⚙"     # configuration
SYM_PROGRESS = "▪"   # progress / neutral status


def label(text: str) -> str:
    """Small-caps styling for BUTTON labels (static text only).

    Same conversion as :func:`small_caps`; a separate name so button
    call-sites read clearly and can be audited/grepped.
    """
    return small_caps(text)


# ---------------------------------------------------------------------------
# Shared label constants — the common wizard/screen vocabulary, built ONCE
# from the helpers above so every screen renders identical typography.
# ---------------------------------------------------------------------------

# Buttons (symbol + small-caps word)
BTN_ENABLE = SYM_ON + " " + label("Enable")
BTN_DISABLE = SYM_OFF + " " + label("Disable")
BTN_BACK = SYM_BACK + " " + label("Back")
BTN_CANCEL = SYM_OFF + " " + label("Cancel")
BTN_RETRY = SYM_NEXT + " " + label("Retry")

# Common field labels (plain small caps, no decoration)
LBL_CHANNEL = label("Channel")
LBL_CHANNEL_ID = label("Channel ID")
LBL_USERNAME = label("Username")
LBL_STATUS = label("Current status")
LBL_ENABLED = label("Enabled") + " " + SYM_ON
LBL_DISABLED = label("Disabled") + " " + SYM_OFF
LBL_ON = label("On") + " " + SYM_ON
LBL_OFF = label("Off") + " " + SYM_OFF

__all__ = [
    "SMALL_CAPS_TABLE",
    "small_caps",
    "label",
    "SYM_SECTION", "SYM_SUB", "SYM_ITEM", "SYM_SEPARATOR",
    "SYM_BACK", "SYM_NEXT", "SYM_ON", "SYM_OFF", "SYM_ADD",
    "SYM_REMOVE", "SYM_INFO", "SYM_WARN", "SYM_LIST", "SYM_CONFIG",
    "SYM_PROGRESS",
    "BTN_ENABLE", "BTN_DISABLE", "BTN_BACK", "BTN_CANCEL", "BTN_RETRY",
    "LBL_CHANNEL", "LBL_CHANNEL_ID", "LBL_USERNAME", "LBL_STATUS",
    "LBL_ENABLED", "LBL_DISABLED", "LBL_ON", "LBL_OFF",
]
