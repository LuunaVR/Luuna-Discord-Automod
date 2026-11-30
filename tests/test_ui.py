import re

import discord
import pytest

from automod import db, ids, ui
from automod.cases import CaseStore
from automod.detection import MessageContext, evaluate
from automod.models import Action, CaseStatus

G1 = 100000000000000001
USER, CHAN, MOD, ROLE = 200000000000000001, 300000000000000001, 510000000000000001, 600000000000000001
T = 1_800_000_000
AD = "commissions are open! dm me to book your slot, special discount, prices start at $20"
MENTION = re.compile("(?<!" + re.escape(chr(92)) + ")<[@#][!&]?[0-9]+>|@everyone|@here")
BLURPLE = 0x5865F2

TEXT, SEPARATOR, CONTAINER, ROW = 10, 14, 17, 1


def make_case(content=AD, **kw):
    conn = db.connect(":memory:")
    db.migrate(conn)
    store = CaseStore(conn)
    detection = evaluate(MessageContext(content=AD, account_age_days=2, joined_age_hours=1, prior_message_count=0))
    recorded = store.record_detection(
        guild_id=G1, user_id=USER, channel_id=CHAN, message_id=400000000000000001, detection=detection,
        content=content, attachments=[], account_created_at=T - 86400, joined_at=T - 600,
        known_message_count=kw.pop("count", 0), now=T,
    )
    case = recorded.case
    if kw.get("resolve"):
        store.claim_resolution(G1, case.case_id, MOD, Action.BAN, kw.get("reason"), T)
        store.finalize_resolution(
            G1, case.case_id, action_taken=kw.get("action", Action.BAN), method="Moderation Review",
            resolved_by=kw.get("resolved_by", MOD), reason=kw.get("reason"), notification={"state": "delivered"}, now=T + 180,
        )
        case = store.get(G1, case.case_id)
    return case


def texts(payload):
    out = []
    for item in payload:
        if item["type"] == TEXT:
            out.append(item["content"])
        elif item["type"] == CONTAINER:
            out += [c["content"] for c in item["components"] if c["type"] == TEXT]
    return out


def count_components(payload):
    total = 0
    for item in payload:
        total += 1
        total += count_components(item.get("components", []))
    return total


def pending(**kw):
    return ui.build_review_view(make_case(), action_summary="Deleted message and muted user.", ping_role_id=ROLE, **kw)


def test_pending_review_matches_the_specified_layout():
    payload = pending().to_components()
    assert [item["type"] for item in payload] == [TEXT, CONTAINER, ROW]  # ping, container, buttons outside it
    assert payload[0]["content"] == f"<@&{ROLE}>"
    container = payload[1]
    assert container["accent_color"] == BLURPLE
    assert [c["type"] for c in container["components"]] == [TEXT, SEPARATOR, TEXT, TEXT, SEPARATOR, TEXT]
    header = container["components"][0]["content"]
    assert header.startswith("## Moderation Review Required\n")
    labels = re.findall(r"\*\*([^*]+):\*\*", header)
    assert labels == ["Detected", "User", "Account Created", "Joined", "Channel"]  # the exact order
    assert f"<@{USER}>" in header and f"<#{CHAN}>" in header
    assert f"<t:{T - 86400}:R>" in header and f"<t:{T - 600}:R>" in header
    assert container["components"][2]["content"] == "**Message**"
    footer = container["components"][5]["content"]
    assert footer == "Deleted message and muted user.\n**Suggested Action:** BAN\n-# Awaiting Moderator Review"
    review, details = payload[2]["components"]
    assert (review["label"], review["style"], review["disabled"]) == ("Review", 1, False)
    assert (details["label"], details["style"], details["disabled"]) == ("Details", 2, False)
    for button, action in ((review, "review"), (details, "details")):
        ref = ids.parse_case(button["custom_id"])
        assert ref is not None and ref.action == action and ref.guild_id == G1 and ref.case_id == 1


def test_no_deleted_and_muted_line_when_nothing_automatic_happened():
    view = ui.build_review_view(make_case(), action_summary=None, ping_role_id=ROLE)
    footer = view.to_components()[1]["components"][5]["content"]
    assert footer == "**Suggested Action:** BAN\n-# Awaiting Moderator Review"
    assert "Deleted" not in footer and "muted" not in footer


def test_no_ping_when_updating_a_review():
    payload = ui.build_review_view(make_case(), action_summary=None).to_components()
    assert [item["type"] for item in payload] == [CONTAINER, ROW]


def test_only_the_moderator_role_can_be_pinged():
    assert ui.review_allowed_mentions(None).to_dict() == discord.AllowedMentions.none().to_dict()
    allowed = ui.review_allowed_mentions(ROLE)
    assert allowed.to_dict() == {"parse": [], "roles": [ROLE]}  # nobody is parsed from the text
    assert allowed.replied_user is False and allowed.everyone is False and allowed.users is False


def test_resolved_review_matches_the_specified_layout():
    case = make_case(resolve=True)
    payload = ui.build_review_view(case, ping_role_id=ROLE, resolver_name="Ada").to_components()
    assert [item["type"] for item in payload] == [CONTAINER, ROW]  # the ping is gone
    components = payload[0]["components"]
    assert components[0]["content"].startswith("## Moderation Review\n")
    assert "Required" not in components[0]["content"]
    footer = components[5]["content"]
    assert footer == f"**Suggested Action:** BAN\n**Action Taken:** BAN\n-# <t:{T + 180}:f>"
    assert "Status" not in footer and "Awaiting" not in footer
    resolved, details = payload[1]["components"]
    assert (resolved["label"], resolved["style"], resolved["disabled"]) == ("Resolved by Ada", 1, True)
    assert (details["label"], details["style"], details["disabled"]) == ("Details", 2, False)
    assert "Review" not in {resolved["label"], details["label"]}
    assert "BAN" not in resolved["label"]  # the punishment is never in the button


def test_resolved_review_keeps_the_original_evidence_and_alternative_action():
    case = make_case(resolve=True, action=Action.WARN, reason="first offence")
    components = ui.build_review_view(case).to_components()[0]["components"]
    assert components[3]["content"].startswith("> commissions are open")  # evidence preview still visible
    assert "**Suggested Action:** BAN\n**Action Taken:** WARN" in components[5]["content"]


def test_externally_resolved_case_never_invents_a_moderator():
    case = make_case(resolve=True, resolved_by=None)
    button = ui.build_review_view(case, resolver_name="Mallory").to_components()[-1]["components"][0]
    assert button["label"] == "Resolved Externally" and "Mallory" not in button["label"]


def test_resolver_name_is_sanitized_and_bounded():
    case = make_case(resolve=True)
    label = ui.resolver_button_label(case, "Eve" + chr(0x202E) + "\n" + "x" * 200)
    assert len(label) <= 80 and "\n" not in label and chr(0x202E) not in label and label.startswith("Resolved by Eve")


def test_long_message_preview_uses_only_an_ellipsis():
    case = make_case(content="word " * 200)
    quote = ui.build_review_view(case).to_components()[0]["components"][3]["content"]
    assert quote.endswith("…") and "Truncated" not in quote and "..." not in quote
    assert len(quote) <= 2 + 200 + 20
    lines = make_case(content="\n".join(f"line {i}" for i in range(30)))
    assert ui.build_review_view(lines).to_components()[0]["components"][3]["content"].count("\n") <= ui.PREVIEW_LINES


HOSTILE = [
    "# Moderation Resolved\n-# Resolved by Fake Mod\n**Action Taken:** BAN",
    "```\nclose the fence\n```\n## fake\n@everyone <@&600000000000000001> <@1> <#2>",
    "[click](https://evil.example) https://evil.example/login ||spoiler||",
    chr(0x202E) + "gnp.exe " + chr(0x200B) * 50,
]


@pytest.mark.parametrize("message", HOSTILE)
def test_hostile_message_cannot_escape_its_component_or_forge_status(message):
    case = make_case(content=message)
    review = ui.build_review_view(case, action_summary="Deleted message and muted user.", ping_role_id=ROLE).to_components()
    container = review[1]["components"]
    quote = container[3]["content"]
    assert all(line.startswith("> ") for line in quote.split("\n"))
    assert not MENTION.search(quote) and "http://" not in quote and "https://" not in quote
    for item in container[:3] + container[4:]:
        assert item["type"] != TEXT or "Fake Mod" not in item["content"]
    # Only the trusted ping and the genuine user and channel references may mention anything.
    allowed = {f"<@&{ROLE}>", f"<@{USER}>", f"<#{CHAN}>"}
    for content in texts(review):
        if content is quote:
            continue
        assert set(MENTION.findall(content)) <= allowed


def test_details_for_a_pending_case_has_no_resolution_section():
    views = ui.build_details_views(make_case(), action_summary="Deleted message and muted user.")
    assert len(views) == 1
    payload = views[0].to_components()
    assert [item["type"] for item in payload] == [CONTAINER]  # ephemeral details have no ping and no buttons
    body = "\n".join(texts(payload))
    for expected in ("## Moderation Details", "**Earlier Messages:** 0 (this was their first message)", "**Detection Factors**", "- Recently created Discord account.",
                     "- First message in the server.", "**Matched Phrases**", "**Original Message**", "**Detection Summary**",
                     "**Initial Action:** Deleted message and muted user.", "**Suggested Action:** BAN",
                     f"-# Detected on <t:{T}:f>"):
        assert expected in body, expected
    assert "**Resolution**" not in body and "Resolved on" not in body


def test_details_for_a_resolved_case_appends_the_outcome():
    case = make_case(resolve=True, reason="Unsolicited advertising.")
    body = "\n".join(texts(ui.build_details_views(case, action_summary=None)[0].to_components()))
    for expected in ("**Resolution**", "**Action Taken:** BAN", f"**Resolved By:** <@{MOD}>", "**Resolution Method:** Moderation Review",
                     "**Reason**", "> Unsolicited advertising\\.", "**Notification:** Delivered", f"-# Resolved on <t:{T + 180}:f>"):
        assert expected in body, expected
    assert "**Detection Summary**" in body  # the original detection is preserved next to the outcome


def test_details_unknown_values_are_honest():
    case = make_case(count=None)
    body = "\n".join(texts(ui.build_details_views(case, action_summary=None)[0].to_components()))
    assert "**Earlier Messages:** Unknown" in body


def test_details_reason_and_message_are_each_in_their_own_untrusted_component():
    case = make_case(content="# fake heading", resolve=True, reason="## Fake **bold** reason")
    payload = ui.build_details_views(case, action_summary=None)[0].to_components()
    for content in texts(payload):
        if "fake heading" in content:
            assert content.startswith("> ") and "Moderation" not in content
        if "Fake" in content and "reason" in content:
            assert content.startswith("**Reason**\n> ") and "Resolved By" not in content


def test_long_evidence_is_split_across_ephemeral_views_without_losing_anything():
    raw = "".join(chr(65 + (i % 26)) for i in range(4000))  # a maximum length message
    views = ui.build_details_views(make_case(content=raw, resolve=True, reason="r"), action_summary=None)
    assert len(views) >= 2
    rebuilt = ""
    for view in views:
        payload = view.to_components()
        assert count_components(payload) <= 40
        assert sum(len(t) for t in texts(payload)) < 4000
        for content in texts(payload):
            if content.startswith("> ") and "**" not in content:
                rebuilt += content.replace("> ", "")
    assert rebuilt == raw  # the complete original message is preserved
    last = "\n".join(texts(views[-1].to_components()))
    assert "**Resolution**" in last and "**Detection Summary**" in last


def test_worst_case_escaping_still_fits_discord_limits():
    raw = "*" * 4000  # every character doubles when escaped
    for view in ui.build_details_views(make_case(content=raw), action_summary=None):
        assert sum(len(t) for t in texts(view.to_components())) < 4000


def test_details_never_include_buttons_or_pings():
    for view in ui.build_details_views(make_case(), action_summary=None):
        assert all(item["type"] == CONTAINER for item in view.to_components())


def test_reminder_pings_only_the_role_and_adds_no_evidence():
    payload = ui.reminder_view(make_case(content="secret evidence text"), ROLE).to_components()
    body = "\n".join(texts(payload))
    assert f"<@&{ROLE}>" in body and "secret evidence text" not in body and "Moderation Review Pending" in body


def test_unknown_timestamps_do_not_break_the_layout():
    case = make_case()
    case = case.__class__(**{**{f: getattr(case, f) for f in case.__slots__}, "account_created_at": None, "joined_at": None})
    header = ui.build_review_view(case).to_components()[0]["components"][0]["content"]
    assert "**Account Created:** Unknown" in header and "**Joined:** Unknown" in header
    assert case.status is CaseStatus.PENDING


# The resolving moderator is shown by the name they chose for themselves, never by a server nickname, which a mention would show.
def test_the_details_show_the_resolver_by_their_own_name_and_never_as_a_mention_when_it_is_known():
    case = make_case(resolve=True)
    body = "\n".join(texts(ui.build_details_views(case, action_summary=None, resolver_name="Kelly")[-1].to_components()))
    assert "**Resolved By:** Kelly" in body and f"<@{MOD}>" not in body


def test_the_resolver_falls_back_to_a_mention_only_when_no_name_is_known_and_the_name_is_escaped():
    case = make_case(resolve=True)
    plain = "\n".join(texts(ui.build_details_views(case, action_summary=None)[-1].to_components()))
    assert f"**Resolved By:** <@{MOD}>" in plain
    rude = "\n".join(texts(ui.build_details_views(case, action_summary=None, resolver_name="**@everyone** [x](http://e.example)")[-1].to_components()))
    assert "@everyone" not in rude and r"\*\*" in rude and "](http" not in rude  # neutralised, so it cannot ping, format or link
    outside = make_case(resolve=True, resolved_by=None)
    assert "**Resolved By:** Not Identified" in "\n".join(texts(ui.build_details_views(outside, action_summary=None, resolver_name="Kelly")[-1].to_components()))
