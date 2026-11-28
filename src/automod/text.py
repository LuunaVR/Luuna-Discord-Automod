"""Text handling for untrusted Discord content.

Three separate representations, never mixed:

* raw: the original message, stored as evidence and never modified here.
* detection: normalized text used only by the detection engine.
* display: escaped text that is safe to place inside a Discord Text Display.
"""

from __future__ import annotations

import re
import unicodedata

# Hard caps so hostile input cannot consume unbounded time or memory.
MAX_DETECTION_CHARS = 8000
MAX_DISPLAY_SOURCE_CHARS = 4000

ELLIPSIS = "…"
_ZWSP = "\u200b"

# Common single character lookalikes that NFKC does not fold.
_CONFUSABLES = str.maketrans(
    {
        "а": "a", "е": "e", "о": "o", "р": "p", "с": "c",
        "х": "x", "у": "y", "і": "i", "ј": "j", "һ": "h",
        "ѕ": "s", "к": "k", "м": "m", "т": "t", "н": "h",
        "ο": "o", "α": "a", "ρ": "p", "ι": "i", "ν": "v",
        "ı": "i", "ɡ": "g", "ℓ": "l",
    }
)

_WHITESPACE_RUN = re.compile(r"[ \t\r\f\v]+")
_NEWLINE_RUN = re.compile(r"\n{3,}")
_MD_SPECIAL = re.compile(r"([\\*_~`|>#\-\[\]()<!:.+=])")
_SCHEME = re.compile(r"(?i)(https?|ftp)://")
_WWW = re.compile(r"(?i)\bwww\.")


def _strip_unsafe(text: str, *, keep_newlines: bool) -> str:
    """Drop control, format (zero width, bidi, variation) and unassigned characters."""
    out: list[str] = []
    for ch in text:
        if ch == "\n":
            out.append("\n" if keep_newlines else " ")
            continue
        if ch in "\t":
            out.append(" ")
            continue
        category = unicodedata.category(ch)
        if category in ("Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp"):
            continue
        if "\ufe00" <= ch <= "\ufe0f" or "\U000e0100" <= ch <= "\U000e01ef":
            continue
        out.append(ch)
    return "".join(out)


def normalize_for_detection(raw: str) -> str:
    """Return lowercase, compatibility folded text for rule matching.

    Folds stylized Unicode (for example mathematical bold), removes invisible
    and directional characters, maps common lookalikes and collapses spacing.
    The input is not modified and the output is never shown to users.
    """
    text = raw[:MAX_DETECTION_CHARS]
    text = unicodedata.normalize("NFKC", text)
    text = _strip_unsafe(text, keep_newlines=True)
    text = text.casefold().translate(_CONFUSABLES)
    # A second pass catches characters that only fold to invisible ones after NFKC.
    text = unicodedata.normalize("NFKC", text)
    text = _WHITESPACE_RUN.sub(" ", text)
    text = _NEWLINE_RUN.sub("\n\n", text)
    return text.strip()


def has_stylized_unicode(raw: str) -> bool:
    """True when NFKC folding changes visible letters (mathematical or fullwidth forms)."""
    sample = raw[:MAX_DETECTION_CHARS]
    for ch in sample:
        if unicodedata.category(ch)[0] == "L" and unicodedata.normalize("NFKC", ch) != ch:
            return True
    return False


def truncate(text: str, limit: int) -> str:
    """Shorten to at most ``limit`` characters using only the ellipsis character."""
    if limit < 1:
        return ""
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + ELLIPSIS


def _neutralize(text: str) -> str:
    """Escape Markdown, break mention and link syntax. Input must be newline normalized."""
    text = _SCHEME.sub(lambda m: m.group(1) + ":" + _ZWSP + "//", text)
    text = _WWW.sub("www." + _ZWSP, text)
    text = text.replace("@", "@" + _ZWSP)
    return _MD_SPECIAL.sub(r"\\\1", text)


def sanitize_plain(value: str) -> str:
    """Clean a short free text value for storage: no control, invisible or directional characters, one line."""
    cleaned = _strip_unsafe(value[:MAX_DISPLAY_SOURCE_CHARS], keep_newlines=False)
    return _WHITESPACE_RUN.sub(" ", cleaned).strip()


def escape_inline(value: str, limit: int = 100) -> str:
    """Make a single line value (name, filename, reason) safe to embed in trusted text."""
    cleaned = _strip_unsafe(value[:MAX_DISPLAY_SOURCE_CHARS], keep_newlines=False)
    cleaned = _WHITESPACE_RUN.sub(" ", cleaned).strip()
    return _neutralize(truncate(cleaned, limit))


def display_quote(raw: str, limit: int | None = None) -> str:
    """Return the message as an escaped Discord blockquote, one quoted line per line.

    Every line is prefixed with ``> `` after escaping, so message content cannot
    open headings, subtext, code fences, lists, links or mentions, and cannot
    escape the quote. Truncation, when requested, happens on the raw text first
    and only uses the ellipsis character.
    """
    text = _strip_unsafe(raw[:MAX_DISPLAY_SOURCE_CHARS], keep_newlines=True)
    text = text.replace("\r", "")
    text = _NEWLINE_RUN.sub("\n\n", text).strip()
    if limit is not None:
        text = truncate(text, limit)
    if not text:
        return "> " + _ZWSP
    return "\n".join("> " + (_neutralize(line) or _ZWSP) for line in text.split("\n"))
