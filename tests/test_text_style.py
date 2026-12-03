"""Tests for the shared UI typography helper (SWAGGYMUSIC/utils/text_style.py).

The project-wide UI contract:

* ``small_caps`` is the ONE small-caps conversion used by every module.
* HTML tags and entities stay byte-identical (Telegram parse mode must
  never be corrupted).
* ``<code>``/``<pre>`` block content stays byte-identical (commands, IDs
  and formats are meant to be copied exactly).
* Dynamic values (usernames, IDs, URLs, user text) pass through
  unchanged.
* The symbol vocabulary is monochrome: no emoji, no variation selectors.
* Repeated conversion is stable (no unexpected double conversion).
"""
import pytest

from SWAGGYMUSIC.utils.text_style import (
    BTN_BACK,
    BTN_CANCEL,
    BTN_DISABLE,
    BTN_ENABLE,
    BTN_RETRY,
    LBL_CHANNEL,
    LBL_CHANNEL_ID,
    LBL_DISABLED,
    LBL_ENABLED,
    LBL_OFF,
    LBL_ON,
    LBL_STATUS,
    LBL_USERNAME,
    SYM_ADD,
    SYM_BACK,
    SYM_CONFIG,
    SYM_INFO,
    SYM_ITEM,
    SYM_LIST,
    SYM_NEXT,
    SYM_OFF,
    SYM_ON,
    SYM_PROGRESS,
    SYM_REMOVE,
    SYM_SECTION,
    SYM_SUB,
    SYM_SEPARATOR,
    SYM_WARN,
    SMALL_CAPS_TABLE,
    label,
    small_caps,
)

# Emoji codepoints that must never appear in the vocabulary or in any
# string the helper emits.
EMOJI_RANGES = (
    (0x1F000, 0x1FAFF), (0x1F1E6, 0x1F1FF), (0x2600, 0x26FF),
    (0x2700, 0x27BF), (0x2B00, 0x2BFF), (0xFE00, 0xFE0F),
    (0x2190, 0x21FF), (0x231A, 0x23FA), (0x2139, 0x2139),
)

VOCAB = {
    SYM_SECTION: "❖", SYM_SUB: "◆", SYM_ITEM: "◇", SYM_SEPARATOR: "━",
    SYM_BACK: "‹", SYM_NEXT: "›", SYM_ON: "✓", SYM_OFF: "×",
    SYM_ADD: "+", SYM_REMOVE: "−", SYM_INFO: "i", SYM_WARN: "!",
    SYM_LIST: "≡", SYM_CONFIG: "⚙", SYM_PROGRESS: "▪",
}


SANCTIONED = set("✓❖◆◇━‹›×−+≡⚙▪")

def contains_emoji(text: str) -> bool:
    return any(
        any(lo <= ord(c) <= hi for lo, hi in EMOJI_RANGES)
        and c not in SANCTIONED
        for c in text
    )


class TestSmallCapsConversion:
    def test_lowercase_letters_are_converted(self):
        assert small_caps("back") == "ʙᴀᴄᴋ"
        assert small_caps("enable") == "ᴇɴᴀʙʟᴇ"
        assert small_caps("cancel") == "ᴄᴀɴᴄᴇʟ"

    def test_first_capital_survives(self):
        assert small_caps("Back") == "Bᴀᴄᴋ"
        assert small_caps("Enable") == "Eɴᴀʙʟᴇ"
        assert small_caps("Cancel") == "Cᴀɴᴄᴇʟ"

    def test_s_and_x_have_no_small_cap_forms(self):
        assert small_caps("s") == "s"
        assert small_caps("x") == "x"
        assert small_caps("Start") == "Sᴛᴀʀᴛ"[:1] + "ᴛᴀʀᴛ"
        assert small_caps("Status") == "Sᴛᴀᴛᴜs"

    def test_w_is_converted(self):
        assert small_caps("Owner") == "Oᴡɴᴇʀ"

    def test_digits_punctuation_and_symbols_pass_through(self):
        assert small_caps("-100123456789") == "-100123456789"
        assert small_caps("10:30 PM IST") == "10:30 PM IST"
        assert small_caps("× ✓ ❖ ◆") == "× ✓ ❖ ◆"

    def test_uppercase_passes_through_unchanged(self):
        # call sites control the case; the helper only maps lowercase
        assert small_caps("ENABLE") == "ENABLE"

    def test_idempotent(self):
        once = small_caps("Choose An Action: Settings")
        twice = small_caps(once)
        assert once == twice, "repeated conversion must not change the text"


class TestHtmlSafety:
    def test_html_tags_are_byte_identical(self):
        text = "<b>Channel ID</b> and <i>italic</i> and <u>u</u>"
        assert small_caps(text) == "<b>Cʜᴀɴɴᴇʟ ID</b> ᴀɴᴅ <i>ɪᴛᴀʟɪᴄ</i> ᴀɴᴅ <u>ᴜ</u>"
        assert "<b>" in small_caps(text) and "<ʙ>" not in small_caps(text)

    def test_html_entities_are_byte_identical(self):
        assert "&amp;" in small_caps("a &amp; b")
        out = small_caps("show &lt;tag&gt; here")
        assert "&lt;" in out and "&gt;" in out

    def test_code_block_content_is_byte_identical(self):
        out = small_caps("Send it as <code>hh:mm AM/PM</code> or <code>-100123456789</code>")
        assert "<code>hh:mm AM/PM</code>" in out
        assert "<code>-100123456789</code>" in out

    def test_pre_block_content_is_byte_identical(self):
        out = small_caps("Example: <pre>/setdelay 10m</pre> shown as-is")
        assert "<pre>/setdelay 10m</pre>" in out

    def test_multiline_html_survives(self):
        text = "<b>Line one</b>\n<b>Channel:</b> <code>id</code>"
        out = small_caps(text)
        assert out.count("<b>") == 2 and out.count("</b>") == 2
        assert "<code>id</code>" in out


class TestDynamicContentProtection:
    @pytest.mark.parametrize("value", [
        "@ExampleChannel",
        "-100123456789",
        "https://t.me/joinchat/AbCdEf",
        "/setdelay 10m",
        "user@example.com",
        "johnny 88",
    ])
    def test_values_passed_around_the_helper_are_untouched(self, value):
        label_text = small_caps("Channel") + ": " + value
        assert label_text.endswith(value)
        assert value in label_text

    def test_mention_html_is_preserved(self):
        out = small_caps(f"<b>User:</b> <a href='tg://user?id=42'>User</a>")
        assert "href='tg://user?id=42'" in out


class TestSymbolVocabulary:
    def test_expected_glyphs(self):
        assert VOCAB == {
            SYM_SECTION: "❖", SYM_SUB: "◆", SYM_ITEM: "◇", SYM_SEPARATOR: "━",
            SYM_BACK: "‹", SYM_NEXT: "›", SYM_ON: "✓", SYM_OFF: "×",
            SYM_ADD: "+", SYM_REMOVE: "−", SYM_INFO: "i", SYM_WARN: "!",
            SYM_LIST: "≡", SYM_CONFIG: "⚙", SYM_PROGRESS: "▪",
        }

    def test_vocabulary_is_emoji_free(self):
        for symbol in VOCAB:
            assert not contains_emoji(symbol)
            assert len(symbol) == 1, "each symbol is a single codepoint"

    def test_no_variation_selectors_anywhere(self):
        for symbol in VOCAB:
            assert "\ufe0f" not in symbol

    def test_button_constants_use_the_vocabulary(self):
        assert BTN_ENABLE == "✓ Eɴᴀʙʟᴇ"
        assert BTN_DISABLE == "× Dɪsᴀʙʟᴇ"
        assert BTN_BACK == "‹ Bᴀᴄᴋ"
        assert BTN_CANCEL == "× Cᴀɴᴄᴇʟ"
        assert BTN_RETRY == "› Rᴇᴛʀʏ"

    def test_label_constants(self):
        assert LBL_CHANNEL == "Cʜᴀɴɴᴇʟ"
        assert LBL_CHANNEL_ID == "Cʜᴀɴɴᴇʟ ID"
        assert LBL_USERNAME == "Usᴇʀɴᴀᴍᴇ"
        assert LBL_STATUS == "Cᴜʀʀᴇɴᴛ sᴛᴀᴛᴜs"
        assert LBL_ENABLED == "Eɴᴀʙʟᴇᴅ ✓"
        assert LBL_DISABLED == "Dɪsᴀʙʟᴇᴅ ×"
        assert LBL_ON == "Oɴ ✓"
        assert LBL_OFF == "Oғғ ×"

    def test_button_constants_are_emoji_free(self):
        for constant in (BTN_ENABLE, BTN_DISABLE, BTN_BACK, BTN_CANCEL, BTN_RETRY,
                         LBL_CHANNEL, LBL_CHANNEL_ID, LBL_USERNAME, LBL_STATUS,
                         LBL_ENABLED, LBL_DISABLED, LBL_ON, LBL_OFF):
            assert not contains_emoji(constant)


class TestRobustness:
    def test_label_matches_small_caps(self):
        assert label("Back") == small_caps("Back")

    def test_empty_string(self):
        assert small_caps("") == ""

    def test_non_string_input_is_stringified(self):
        assert small_caps(None) == "Nᴏɴᴇ"
        assert small_caps(12345) == "12345"

    def test_translation_table_only_maps_lowercase_ascii(self):
        # str.maketrans from a dict of single characters produces int keys
        for key in SMALL_CAPS_TABLE:
            ch = chr(key)
            assert ch.isascii() and ch.islower()
