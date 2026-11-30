from pathlib import Path
from types import SimpleNamespace

import pytest

from automod import discord_gateway as dg
from automod import text as textlib
from automod import ui as case_ui
from automod.bot import _attachments_note

SRC = Path(__file__).resolve().parents[1] / "src" / "automod"
A, B = "123456789012345678", "9" * 18  # made up ids
GOOD = f"https://cdn.discordapp.com/attachments/{A}/{B}/piece.png?ex=65a1b2c3&is=65a0a3d3&hm=0123abcd&"
MEDIA = f"https://media.discordapp.net/attachments/{A}/{B}/piece.png?width=400&height=300"


@pytest.mark.parametrize("url", [GOOD, MEDIA, f"https://cdn.discordapp.com/attachments/{A}/{B}/my%20art_v2.jpeg"])
def test_discords_own_attachment_links_are_accepted(url):
    assert textlib.discord_file_url(url) == url


@pytest.mark.parametrize("url", [
    "", "http://cdn.discordapp.com/attachments/%s/%s/a.png" % (A, B),            # not https
    "https://cdn.example.com/attachments/%s/%s/a.png" % (A, B),                  # another host
    "https://cdn.discordapp.com.evil.test/attachments/%s/%s/a.png" % (A, B),     # lookalike host
    "https://user:pw" + "@cdn.discordapp.com/attachments/%s/%s/a.png" % (A, B),  # credentials in the link
    "https://cdn.discordapp.com/attachments/%s/%s/a.png)[click](https://evil.test)" % (A, B),  # breaks out of Markdown
    "https://cdn.discordapp.com/attachments/%s/%s/a.png x" % (A, B),             # whitespace
    "https://cdn.discordapp.com/attachments/%s/%s/a.png\n" % (A, B),             # newline
    "https://cdn.discordapp.com/attachments/12/34/a.png",                        # not real ids
    "https://cdn.discordapp.com/avatars/%s/a.png" % A,                           # not an attachment
    "javascript:alert(1)", "data:text/html,hi",
    "https://cdn.discordapp.com/attachments/%s/%s/%s" % (A, B, "x" * 300),       # absurdly long name
    "https://cdn.discordapp.com/attachments/%s/%s/a.png?" % (A, B) + "q=" + "x" * 900,  # absurdly long query
])
def test_anything_else_is_refused(url):
    assert textlib.discord_file_url(url) is None


def test_metadata_keeps_discords_link_only_and_nothing_secret_from_other_hosts():
    message = SimpleNamespace(attachments=[
        SimpleNamespace(filename="a.png", size=10, content_type="image/png", url=GOOD),
        SimpleNamespace(filename="b.png", size=10, content_type="image/png", url="https://cdn.example/?sig=SECRET"),
        SimpleNamespace(filename="c.png", size=10, content_type="image/png"),
    ])
    first, second, third = dg.attachment_metadata(message)
    assert first == {"name": "a.png", "size": 10, "content_type": "image/png", "url": GOOD}
    assert set(second) == {"name", "size", "content_type"} and set(third) == {"name", "size", "content_type"}
    assert "SECRET" not in str(second)


def test_the_details_note_links_images_but_never_other_files_and_rechecks_what_was_stored():
    note = _attachments_note([
        {"name": "piece.png", "size": 1000, "content_type": "image/png", "url": GOOD},
        {"name": "run.exe", "size": 5, "content_type": "application/octet-stream", "url": GOOD},   # a file is never linked
        {"name": "tampered.png", "size": 5, "content_type": "image/png", "url": "https://evil.test/x.png"},  # not Discord's
        {"name": "old.png", "size": 5, "content_type": "image/png"},                               # stored before links were kept
        {"name": "disguised.png", "size": 5, "content_type": "application/octet-stream", "url": GOOD},  # named like an image only
    ])
    assert f"- [Open Image]({GOOD}) {textlib.escape_inline('piece.png', 80)} (1 KB)" in note
    assert note.count("Open Image") == 1 and "evil.test" not in note
    for plain in ("run.exe", "tampered.png", "old.png", "disguised.png"):
        assert f"- {textlib.escape_inline(plain, 80)} (1 KB)" in note
    assert "never downloads or keeps images" in note and "Look at the image before you resolve this case." in note
    assert "stops working once the case is resolved" in note and "no longer available" not in note
    done = _attachments_note([{"name": "piece.png", "size": 1000, "content_type": "image/png", "url": GOOD}], resolved=True)
    assert "The image is no longer available" in done and "Look at the image before" not in done  # said plainly once a case is resolved
    assert "never downloads or keeps" not in _attachments_note([{"name": "a.pdf", "size": 1, "content_type": "application/pdf", "url": GOOD}])
    assert _attachments_note([]) is None


def test_a_hostile_filename_cannot_break_the_link_line():
    note = _attachments_note([{"name": "](https://evil.test) **x**\n# head", "size": 1, "content_type": "image/png", "url": GOOD}])
    link_line = note.splitlines()[1]
    assert link_line.startswith(f"- [Open Image]({GOOD}) ") and "\n" not in link_line
    assert "](https://evil.test)" not in link_line.split(GOOD, 1)[1]


def test_the_note_is_shown_in_the_private_details_view_only():
    from automod.models import Case, CaseStatus, Action

    case = Case(
        guild_id=1, case_id=1, user_id=2, channel_id=3, message_id=4, status=CaseStatus.PENDING, category="art_commission_spam",
        rule="newcomer_showcase_post", rules_version="1", detection={"explanation": "x", "factors": [], "matched_phrases": []},
        suggested_action=Action.KICK, account_created_at=None, joined_at=None, known_message_count=0, original_content="hi",
        attachments=[], initial_actions=[], review_channel_id=None, review_message_id=None, detected_at=1, version=0,
    )
    note = _attachments_note([{"name": "piece.png", "size": 1, "content_type": "image/png", "url": GOOD}])
    details = case_ui.build_details_views(case, action_summary=None, attachments_note=note)
    assert GOOD in str(details[0].to_components())
    assert GOOD not in str(case_ui.build_review_view(case).to_components())  # the review message in the channel never carries it


def test_no_code_ever_fetches_saves_or_reads_an_attachment():
    import re

    banned = re.compile(r"attachments?\w*\.(?:read|save|to_file|url)|\.to_file\(|ClientSession|urlopen\(|httpx|requests\.")
    for path in SRC.glob("*.py"):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            assert not banned.search(line), f"{path.name}:{number} fetches or saves an attachment"


@pytest.mark.parametrize(("size", "label"), [
    (0, "0 KB"), (1, "1 KB"), (1000, "1 KB"), (1024, "1 KB"), (1025, "2 KB"), (233798, "229 KB"),
    (1023 * 1024, "1023 KB"), (1023 * 1024 + 1, "1 MB"), (1024 * 1024, "1 MB"), (1024 * 1024 + 1, "2 MB"), (5_300_000, "6 MB"),
])
def test_file_sizes_are_rounded_up_to_a_whole_kb_or_mb(size, label):
    assert textlib.file_size_label(size) == label
