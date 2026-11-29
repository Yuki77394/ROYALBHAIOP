"""Shared text styling for bot UI text — the ONE small-caps helper.

Every module that renders small-caps headings/labels/buttons (the
centralized logger, the wizards, the schedule UI) must use
:func:`small_caps` from here instead of keeping private translation
tables, so the style stays identical everywhere and dynamic content is
never converted by accident.

``small_caps`` converts ONLY ASCII letters into the Unicode
small-capital forms; digits, punctuation, emoji, other scripts and any
user-provided content passed through it keep their exact characters —
so entity offsets and HTML structure are never affected by it.
"""

# Unicode has NO small-capital "s" and "x" — those letters intentionally
# stay as they are (the same convention the rest of the UI already uses).
SMALL_CAPS_TABLE = str.maketrans({
    "a": "ᴀ", "b": "ʙ", "c": "ᴄ", "d": "ᴅ", "e": "ᴇ",
    "f": "ғ", "g": "ɢ", "h": "ʜ", "i": "ɪ", "j": "ᴊ",
    "k": "ᴋ", "l": "ʟ", "m": "ᴍ", "n": "ɴ", "o": "ᴏ",
    "p": "ᴘ", "q": "ǫ", "r": "ʀ", "t": "ᴛ", "u": "ᴜ",
    "v": "ᴠ", "w": "ᴡ", "y": "ʏ", "z": "ᴢ",
})


def small_caps(text: str) -> str:
    """Small-caps styling for STATIC bot text (headings, labels, buttons).

    Only ASCII letters are translated; everything else — digits,
    punctuation, emoji, HTML markup, user-provided values — passes
    through unchanged.  Never raises; non-string input is stringified.
    """
    try:
        return str(text).translate(SMALL_CAPS_TABLE)
    except Exception:
        return str(text)


__all__ = ["SMALL_CAPS_TABLE", "small_caps"]
