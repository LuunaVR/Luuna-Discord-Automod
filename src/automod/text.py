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


_DISCORD_FILE_URL = re.compile(
    r"https://(?:cdn\.discordapp\.com|media\.discordapp\.net)/attachments/[0-9]{15,22}/[0-9]{15,22}/"
    r"[A-Za-z0-9._%~+-]{1,200}(?:\?[A-Za-z0-9_=&%.~+-]{0,600})?$"
)


def discord_file_url(url: str) -> str | None:
    """The link if it is one of Discord's own attachment links, else None.

    The strict shape means a stored or shown link can only ever point at Discord's file host, and contains
    nothing that could break out of a Markdown link. The bot never fetches these links. A moderator opens one
    in their own browser, so the file never touches the machine the bot runs on.
    """
    return url if len(url) <= 900 and _DISCORD_FILE_URL.fullmatch(url) else None


def file_size_label(size: int) -> str:
    """A file size rounded up to a whole KB, or a whole MB from a megabyte on, such as 229 KB or 2 MB."""
    kb = -(-max(0, int(size)) // 1024)
    return f"{kb} KB" if kb < 1024 else f"{-(-int(size) // (1024 * 1024))} MB"


def has_stylized_unicode(raw: str) -> bool:
    """True when NFKC folding changes visible letters (mathematical or fullwidth forms)."""
    sample = raw[:MAX_DETECTION_CHARS]
    for ch in sample:
        if unicodedata.category(ch)[0] == "L" and unicodedata.normalize("NFKC", ch) != ch:
            return True
    return False


def _is_emoji(ch: str) -> bool:
    code = ord(ch)
    return 0x1F000 <= code <= 0x1FAFF or 0x2600 <= code <= 0x26FF or 0xFE00 <= code <= 0xFE0F or code == 0x200D


def has_stylized_name(name: str) -> bool:
    """True when a display name is mostly styled lookalike letters and decorations instead of plain text.

    The whole name is judged: one emoji or one fancy letter in an otherwise ordinary name does not count.
    A stylized name is only ever a supporting signal and never decides anything alone.
    """
    chars = [ch for ch in name[:64] if not ch.isspace() and not _is_emoji(ch)]  # emoji are ordinary in names
    if len(chars) < 4:
        return False
    styled = 0
    for ch in chars:
        category = unicodedata.category(ch)
        if category[0] == "L" and unicodedata.normalize("NFKC", ch) != ch:
            styled += 1  # mathematical, fullwidth or enclosed letters
        elif category in ("So", "Sk", "Mn", "Me") or (ord(ch) > 0x7F and category[0] == "P"):
            styled += 1  # decorative symbols, combining marks and unusual punctuation
    return styled >= 3 and styled / len(chars) >= 0.5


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
