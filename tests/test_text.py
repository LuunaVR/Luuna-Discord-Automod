import re

from hypothesis import given, settings, strategies as st

from automod import text

ZWSP = chr(0x200B)
RLO = chr(0x202E)
BOM = chr(0xFEFF)

# Anything Discord would parse as a mention or channel reference.
MENTION = re.compile("(?<!" + re.escape(chr(92)) + ")<[@#][!&]?[0-9]+>|@everyone|@here")


def test_stylized_unicode_is_folded_for_detection():
    stylized = "".join(chr(0x1D403 + i) for i in range(0)) + "𝐃𝐌 𝐌𝐄 𝐍𝐎𝐖"
    assert text.normalize_for_detection(stylized) == "dm me now"
    assert text.has_stylized_unicode(stylized)
    assert not text.has_stylized_unicode("plain ascii DM me")


def test_invisible_and_directional_characters_are_removed():
    raw = f"d{ZWSP}m{RLO} m{BOM}e"
    assert text.normalize_for_detection(raw) == "dm me"


def test_cyrillic_lookalikes_fold():
    assert text.normalize_for_detection("c" + chr(0x43E) + "mmissions") == "commissions"


def test_raw_is_never_modified():
    raw = f"# hi{ZWSP}\n@everyone"
    copy = str(raw)
    text.normalize_for_detection(raw)
    text.display_quote(raw)
    assert raw == copy


def test_display_quote_neutralizes_markdown_structure():
    out = text.display_quote("# Moderation Resolved\n-# Status: Resolved\n```\n> nested\n1. item")
    assert all(line.startswith("> ") for line in out.split("\n"))
    for line in out.split("\n"):
        body = line[2:]
        assert not body.startswith(("#", "-#", "`", ">"))
    assert "```" not in out


def test_display_quote_breaks_mentions_and_links():
    out = text.display_quote("@everyone @here <@123> <@&456> <#789> http://evil.example [a](https://b.example)")
    assert not MENTION.search(out)
    assert "http://" not in out
    assert "https://" not in out
    assert "](" not in out


def test_truncation_uses_only_ellipsis_and_respects_limit():
    out = text.truncate("a" * 500, 200)
    assert len(out) == 200
    assert out.endswith(text.ELLIPSIS)
    assert text.truncate("short", 200) == "short"
    assert "..." not in text.truncate("b" * 50, 10)


def test_escape_inline_is_single_line():
    out = text.escape_inline("evil\n## Fake **Name** <@1>")
    assert "\n" not in out
    assert not MENTION.search(out)


@settings(max_examples=300, deadline=None)
@given(st.text())
def test_display_quote_always_quoted_and_bounded(raw):
    out = text.display_quote(raw, 200)
    assert len(out.split("\n")) >= 1
    assert all(line.startswith("> ") for line in out.split("\n"))
    assert not MENTION.search(out)
    assert len(out) <= 200 * 4 + 400


@settings(max_examples=300, deadline=None)
@given(st.text())
def test_normalization_is_idempotent_and_bounded(raw):
    once = text.normalize_for_detection(raw)
    assert len(once) <= text.MAX_DETECTION_CHARS * 4
    assert text.normalize_for_detection(once) == once
