import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = [ROOT / "README.md", ROOT / "CHANGELOG.md", ROOT / "LICENSE.md", ROOT / "THIRD_PARTY_NOTICES.md", ROOT / "SECURITY.md",
        *sorted((ROOT / "docs").glob("*.md"))]
EM, EN = chr(0x2014), chr(0x2013)


def body(path):
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_relative_links_resolve(path):
    for target in re.findall(r"\]\(([^)\s]+)\)", body(path)):
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        assert (path.parent / target.split("#")[0]).exists(), f"{path.name} links to missing {target}"


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_no_em_or_en_dashes(path):
    text = body(path)
    assert EM not in text and EN not in text


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_documents_contain_no_private_paths_or_addresses(path):
    text = body(path)
    assert not re.search(r"[A-Za-z]:\\Users\\", text) and not re.search(r"/home/(?!user|example)\w+", text)


def test_readme_follows_the_agreed_structure_and_wording():
    text = body(ROOT / "README.md")
    headings = re.findall(r"^## (.+)$", text, re.M)
    assert headings == [
        "Why", "What it does", "How it works", "See it", "Getting started", "Light on resources", "Documentation", "Limits",
        "Contributing", "License", "AI Assisted Development",
    ]
    assert text.startswith("# Luuna Discord AutoMod")
    assert ("You're welcome to use, modify, and share this project. However, selling or commercially distributing it, including "
            "modified versions and derivative works, requires my prior written permission.") in text
    assert "See the [full license and legal terms](LICENSE.md) for details." in text
    assert ("Claude Sonnet 5.5 and Opus 5.5 were the primary AI agents used to assist with implementation, debugging, testing, and "
            "documentation throughout this project.") in text
    assert ("If you have an issue with the use of AI in development, simply don't use the project. Nobody is forcing you to, and I'm "
            "not interested in debating it.") in text
    assert "apolog" not in text.split("## AI Assisted Development")[1].lower()  # the disclosure stays unsoftened


def test_the_license_is_not_described_as_open_source_and_has_the_required_terms():
    text = body(ROOT / "LICENSE.md")
    lowered = text.lower()
    assert "is not an open source license as defined by the open source initiative" in lowered
    for required in ("prior written permission", "carry forward", "as is", "no obligation to provide maintenance",
                     "renaming, rebranding", "even if that community earns money", "third party notices",
                     "limitation of liability", "no warranty"):
        assert required in lowered, required
    # It must not be substituted by a standard license.
    assert not re.search(r"(MIT|GPL|AGPL|LGPL|Apache|BSD)", text)
    assert "copyright (c) 2026 luunavr" in lowered and "draft" not in lowered and "to be confirmed" not in lowered
    assert "governing law" not in lowered  # no jurisdiction, which would reveal a location


def test_every_documented_environment_variable_exists_in_the_code():
    docs = body(ROOT / "docs" / "configuration.md")
    config = body(ROOT / "src" / "automod" / "config.py") + body(ROOT / "src" / "automod" / "__main__.py")
    for variable in re.findall(r"`(AUTOMOD_[A-Z_]+)`", docs):
        assert variable in config, variable


def test_documented_defaults_match_the_code():
    from automod.config import DEFAULT_REMINDER_OFFSETS
    from automod.detection import DetectionSettings

    d = DetectionSettings()
    assert (d.established_message_count, d.kick_suggestion_account_days, d.recent_account_days, d.recent_join_hours) == (25, 60, 30, 48)
    assert DEFAULT_REMINDER_OFFSETS == (3600, 86400)
    text = body(ROOT / "docs" / "configuration.md")
    for expected in ("| Established member messages | 25 |", "| Kick suggestion account age | 60 days |",
                     "| Recently created account | 30 days |", "| Recently joined | 48 hours |", "1 hour and 24 hours"):
        assert expected in text


def test_documented_notice_texts_and_automatic_default_match_the_code():
    from automod.config import DEFAULT_TEMPLATE_ENABLED, DEFAULT_TEMPLATES
    from automod.detection import DetectionSettings

    text = body(ROOT / "docs" / "configuration.md")
    for key, label in (("ban", "Ban"), ("kick", "Kick"), ("warn", "Warning"), ("mute", "Mute"),
                       ("false_positive", "Flagged by mistake"), ("restricted", "Under review")):
        sentence = DEFAULT_TEMPLATES[key].split("\n", 1)[1].replace("{server}", "the server")
        sent = "yes" if DEFAULT_TEMPLATE_ENABLED[key] else "no"
        assert f"| {label} | {sent} | {sentence} |" in text, key
    assert DetectionSettings().automatic_action == "delete"
    assert "| Automatic Action | delete |" in text


def test_the_documented_action_limits_match_the_real_defaults():
    from automod.ratelimit import DEFAULT_POLICIES

    units = {60: "minute", 600: "10 minutes", 3600: "hour", 86400: "day"}

    def fmt(limits):
        return ", ".join(f"{limit.count} per {units[limit.seconds]}" for limit in limits) or "none"

    text = body(ROOT / "docs" / "security.md")
    rows = [("Message deletion", "delete_message"), ("Ban", "ban"), ("Kick", "kick"), ("Mute or unmute", "role_change"),
            ("Direct message", "dm"), ("Posted or edited message", "post"), ("Owner notice", "owner_notice"),
            ("Member and ban lookups", "lookup"), ("Message history reads for a rescan", "history"), ("Review submissions", "review_submit"),
            ("Direct message replies", "admin_reply"), ("Button and form clicks", "interaction")]
    for label, kind in rows:
        policy = DEFAULT_POLICIES[kind]
        expected = f"| {label} | {fmt(policy.per_guild)} | {fmt(policy.overall)} | {fmt(policy.per_subject)} |"
        assert expected in text, label
    assert set(DEFAULT_POLICIES) == {kind for _, kind in rows}  # every limited kind is documented


DIAGRAMS = ROOT / "docs" / "assets" / "diagrams"
SMALL_WORDS = {"of", "for", "to", "and", "or", "at", "in", "on", "the"}


def test_no_mermaid_blocks_or_text_art_are_left_in_the_documents():
    for path in DOCS:
        text = body(path)
        assert "```mermaid" not in text, f"{path.name} still has a Mermaid block, which GitHub renders with an intrusive overlay"
        assert not re.search("[─-╿]|^\\s*\\+[-=]{3,}\\+|\\w\\s*(?:-->|==>|->>)\\s*\\w", text, re.M), (
            f"{path.name} contains text art or arrow text")


def picture_references(path):
    text = body(path)
    pictures = re.findall(r"<picture>(.*?)</picture>", text, re.S)
    return [(re.search(r'srcset="([^"]+)"', p).group(1), re.search(r'src="([^"]+)"', p.split("<img", 1)[1]).group(1),
             re.search(r'alt="([^"]*)"', p).group(1)) for p in pictures]


def test_every_diagram_is_a_light_and_dark_picture_with_alt_text_that_exists():
    used = set()
    for path in DOCS:
        for dark, light, alt in picture_references(path):
            assert len(alt.split()) >= 6, f"{path.name}: the alt text of {light} is too short to describe the diagram"
            for reference, theme in ((dark, "dark"), (light, "light")):
                target = (path.parent / reference).resolve()
                assert target.is_file(), f"{path.name} points to missing {reference}"
                assert target.parent == DIAGRAMS and target.stem.endswith("-" + theme)
                used.add(target.stem[: -len(theme) - 1])
    sources = {p.stem for p in DIAGRAMS.glob("*.mmd")}
    assert used == sources, "every diagram source is used, and every used diagram has its source next to the images"
    for name in sources:
        assert (DIAGRAMS / f"{name}-light.png").is_file() and (DIAGRAMS / f"{name}-dark.png").is_file()


def test_diagram_labels_are_short_title_case_and_contain_nothing_private():
    for source in DIAGRAMS.glob("*.mmd"):
        text = source.read_text(encoding="utf-8")
        labels = re.findall(r'\["([^"]+)"\]|\{"([^"]+)"\}|\|"([^"]+)"\|', text) + [(m, "", "") for m in re.findall(r'subgraph \w+\["([^"]+)"\]', text)]
        assert labels, source.name
        for label in ("".join(group) for group in labels):
            words = label.replace("<br/>", " ").split()
            assert 1 <= len(words) <= 4, f"{source.name}: '{label}' is not 1 to 4 words"
            for word in words:
                assert word in SMALL_WORDS or word[0].isupper() or word[0].isdigit(), f"{source.name}: '{label}' is not Title Case"
        assert not re.search(r"\d+\.\d+\.\d+\.\d+|:\d{2,5}\b|[A-Za-z]:\\|/home/|https?://|@", text), source.name


def test_documentation_images_exist_and_are_small():
    readme = body(ROOT / "README.md")
    images = re.findall(r"!\[[^\]]*\]\((docs/assets/[^)\s]+)\)", readme)
    assert len(images) >= 6
    for image in images + [str(p.relative_to(ROOT)) for p in DIAGRAMS.glob("*.png")]:
        file = ROOT / image
        assert file.is_file() and file.stat().st_size < 400_000, image


def test_images_carry_no_metadata():
    import sys

    sys.path.insert(0, str(ROOT / "tools" / "render_docs"))
    import media

    pictures = media.images(ROOT / "docs" / "assets")
    assert len(pictures) >= 17
    assert [problem for path in pictures for problem in media.problems(path)] == []
