import re

import pytest

from automod import admin_ui, ids, modals
from automod.admin import GuildStructure, PanelData, SimulationOutcome
from automod.config import GuildConfig
from automod.health import PanelSummary, Report, Check
from automod.models import Action, Stats

SESSION = "0123456789abcdef"
G1 = 100000000000000001
T = 1_800_000_000
TEXT, SEPARATOR, CONTAINER, ROW, STRING_SELECT, USER_SELECT, ROLE_SELECT, CHANNEL_SELECT = 10, 14, 17, 1, 3, 5, 6, 8


def walk(components):
    for c in components:
        yield c
        yield from walk(c.get("components", []))
        if "accessory" in c:
            yield from walk([c["accessory"]])


# Review modal.
def test_review_modal_matches_the_specification():
    actions = [Action.BAN, Action.KICK, Action.MUTE, Action.WARN, Action.NO_ACTION, Action.FALSE_POSITIVE]
    modal = modals.review_modal(G1, 7, actions, Action.BAN)
    payload = modal.to_dict()
    assert payload["title"] == "Moderation Review"
    ref = ids.parse_case(payload["custom_id"])
    assert ref is not None and (ref.action, ref.guild_id, ref.case_id) == ("review_modal", G1, 7)
    labels = [c for c in payload["components"] if c["type"] == 18]
    assert [c["label"] for c in labels] == ["Moderation Action", "Reason"]
    select = labels[0]["component"]
    assert select["type"] == STRING_SELECT and select["placeholder"] == "Select an Action" and select["required"] is True
    assert [o["label"] for o in select["options"]] == [
        "Ban (Recommended)", "Kick", "Mute", "Warn", "No Action", "False Positive"]
    assert [o["value"] for o in select["options"]] == ["BAN", "KICK", "MUTE", "WARN", "NO ACTION", "FALSE POSITIVE"]
    assert not any(o.get("default") for o in select["options"])  # nothing is preselected
    reason = labels[1]
    assert reason["description"] == "Provide a reason if selecting an alternative action."
    assert reason["component"]["required"] is False and reason["component"]["max_length"] == 500


@pytest.mark.parametrize("recommended", [Action.BAN, Action.KICK, Action.WARN, Action.MUTE])
def test_recommended_action_always_leads_and_appears_once(recommended):
    options = modals.review_options(list(Action), recommended)
    assert options[0].label == f"{recommended.label} (Recommended)"
    assert [o.value for o in options].count(recommended.value) == 1
    assert len(options) == 6 and not any(o.default for o in options)


def test_unauthorized_actions_are_not_offered_and_unavailable_recommendation_is_not_shown():
    options = modals.review_options([Action.MUTE, Action.WARN, Action.NO_ACTION, Action.FALSE_POSITIVE], Action.BAN)
    assert [o.label for o in options] == ["Mute", "Warn", "No Action", "False Positive"]
    assert not any("Recommended" in o.label for o in options)


def test_review_modal_has_no_checkboxes_or_extra_steps():
    payload = modals.review_modal(G1, 1, list(Action), Action.BAN).to_dict()
    types = {c["type"] for c in walk(payload["components"])}
    assert types <= {18, STRING_SELECT, 4}  # labels, a select and a text input only


# Submission parsing.
def submit(**fields):
    comps = []
    for custom_id, value in fields.items():
        if custom_id == "action":
            comps.append({"type": 18, "id": 1, "component": {"type": 3, "custom_id": "action", "values": value}})
        else:
            comps.append({"type": 18, "id": 2, "component": {"type": 4, "custom_id": custom_id, "value": value}})
    return {"custom_id": "x", "components": comps}


def test_review_submission_is_parsed_from_the_raw_payload():
    assert modals.parse_review_submission(submit(action=["BAN"], reason="spam")) == ("BAN", "spam")
    assert modals.parse_review_submission(submit(action=["WARN"])) == ("WARN", None)
    assert modals.parse_review_submission({"components": []}) == (None, None)


@pytest.mark.parametrize(
    "garbage",
    [{}, {"components": "x"}, {"components": [None, 1, "a", []]}, {"components": [{"component": {"custom_id": 5, "values": 3}}]},
     {"components": [{"component": {"custom_id": "action", "values": [1, None, {}]}}]},
     {"components": [{"components": [{"components": [{"components": [{"components": [{"components": [{"components": [{"custom_id": "action", "values": ["BAN"]}]}]}]}]}]}]}]}],
)
def test_malformed_submissions_never_crash_and_yield_nothing_usable(garbage):
    action, reason = modals.parse_review_submission(garbage)
    assert action in (None, ) or isinstance(action, str)
    assert reason is None or isinstance(reason, str)


def test_submission_parsing_is_bounded():
    huge = {"components": [{"component": {"custom_id": f"f{i}", "value": "x" * 10**6}} for i in range(500)]}
    values = modals.modal_values(huge)
    assert len(values) <= modals.MAX_FIELDS and all(len(v[0]) <= modals.MAX_VALUE_LENGTH for v in values.values())


# Test, detection and notification modals.
def test_simulation_modal_fields():
    payload = modals.simulation_modal(SESSION).to_dict()
    assert payload["title"] == "Test Detection"
    assert ids.parse_admin(payload["custom_id"]).action == "test_modal"
    assert [c["label"] for c in payload["components"]] == [
        "Message", "User ID (Optional)", "Account Age (Days)", "Days Since Joining", "Previous Messages"]
    assert [c["component"]["required"] for c in payload["components"]] == [True, False, False, False, False]


def test_detection_modal_prefills_current_values_and_parses_valid_input():
    cfg = GuildConfig()
    payload = modals.detection_modal(SESSION, cfg).to_dict()
    defaults = {c["component"]["custom_id"]: c["component"].get("value") for c in payload["components"]}
    assert defaults["established"] == "5" and defaults["kick_days"] == "60" and defaults["reminders"] == "1, 24"
    updates, errors = modals.parse_detection_values(
        {"established": ["40"], "kick_days": ["45.5"], "account_days": ["30"], "auto_action": ["delete and mute"], "reminders": ["1, 6, 24"]})
    assert not errors
    assert updates["detection"] == {"established_message_count": 40, "kick_suggestion_account_days": 45.5,
                                    "recent_account_days": 30.0, "automatic_action": "delete_and_mute"}
    assert updates["reminder_offsets"] == [3600, 21600, 86400]
    none, _ = modals.parse_detection_values({"established": ["25"], "kick_days": ["60"], "account_days": ["30"], "auto_action": ["none"], "reminders": [""]})
    assert none["reminder_offsets"] == []


@pytest.mark.parametrize(
    "bad",
    [
        {"established": ["0"]}, {"established": ["abc"]}, {"established": ["1.5"]}, {"established": ["99999"]},
        {"kick_days": ["-1"]}, {"account_days": ["99999"]}, {"auto_action": ["maybe"]}, {"auto_action": [""]}, {"auto_action": ["mute"]},
        {"reminders": ["24, 1"]}, {"reminders": ["1, 1"]}, {"reminders": ["a"]}, {"reminders": ["1,2,3,4,5,6"]}, {"reminders": ["0"]},
    ],
)
def test_invalid_detection_settings_are_rejected_with_plain_messages(bad):
    base = {"established": ["25"], "kick_days": ["60"], "account_days": ["30"], "auto_action": ["delete"], "reminders": ["1, 24"]}
    updates, errors = modals.parse_detection_values({**base, **bad})
    assert updates is None and errors and all(isinstance(e, str) and e.endswith(".") for e in errors)


def test_notification_modal_and_parsing():
    cfg = GuildConfig()
    payload = modals.notifications_modal(SESSION, cfg).to_dict()
    assert [c["label"] for c in payload["components"]] == [
        "Ban Notice", "Kick Notice", "Warning Notice", "Mute Notice", "False Positive Notice"]
    parsed = modals.parse_notification_values({"ban": ["You are banned from {server}."], "kick": [""], "warn": ["  "]})
    assert parsed["templates"] == {"ban": "You are banned from {server}."}
    assert parsed["template_enabled"]["ban"] is True and parsed["template_enabled"]["kick"] is False
    assert parsed["template_enabled"]["mute"] is False  # absent means nothing is sent


# Admin layouts.
def panel_data(**kw):
    return PanelData(G1, kw.get("name", "Server Name"), PanelSummary("Healthy", "Good", "Good", "Connected"),
                     Stats(0, 8, 1), T - 120)


def test_management_panel_matches_the_specification():
    payload = admin_ui.panel_view(SESSION, panel_data()).to_components()
    assert [c["type"] for c in payload] == [CONTAINER, ROW]
    body = "\n".join(c["content"] for c in payload[0]["components"] if c["type"] == TEXT)
    for expected in ("## Automated Moderation", "**Server:** Server Name", "**Status:** Healthy", "**Permissions:** Good",
                     "**Configuration:** Good", "**Database:** Connected", "**Pending Reviews:** 0", "**Resolved Cases:** 8",
                     "**False Positives:** 1", f"-# Last Checked: <t:{T - 120}:R>"):
        assert expected in body, expected
    buttons = payload[1]["components"]
    assert [(b["label"], b["style"]) for b in buttons] == [("Recheck", 1), ("Configure", 2), ("Test", 2), ("Rescan", 2)]
    assert all(ids.parse_admin(b["custom_id"]).session == SESSION for b in buttons)
    assert not any(b["label"] in ("Enable", "Disable", "Switch Server") for b in buttons)


def test_panel_can_be_disabled_once_its_work_is_done():
    buttons = admin_ui.panel_view(SESSION, panel_data(), disabled=True).to_components()[1]["components"]
    assert all(b["disabled"] for b in buttons)


def test_server_name_cannot_forge_panel_fields():
    nasty = "Evil\n**Status:** Healthy\n## Fake <@1> @everyone"
    payload = admin_ui.panel_view(SESSION, panel_data(name=nasty)).to_components()
    header = payload[0]["components"][0]["content"]
    assert header.count("**Status:**") == 1 and "\nEvil" not in header
    assert not re.search(r"(?<!\\)<@1>|@everyone", header)


def test_server_menu_lists_only_what_it_is_given_with_a_native_select():
    servers = [(G1 + i, f"Server {i}") for i in range(3)]
    payload = admin_ui.server_select_view(SESSION, servers, has_prev=False, has_next=False).to_components()
    assert payload[0]["components"][0]["content"] == "## Automated Moderation\nSelect a server to continue."
    select = payload[1]["components"][0]
    assert select["type"] == STRING_SELECT and select["placeholder"] == "Select a Server"
    assert [o["value"] for o in select["options"]] == [str(g) for g, _ in servers]
    assert len(payload) == 2  # no pagination buttons when everything fits


def test_server_menu_never_exceeds_discords_option_limit_and_paginates():
    servers = [(G1 + i, f"S{i}") for i in range(40)]
    payload = admin_ui.server_select_view(SESSION, servers, has_prev=False, has_next=True).to_components()
    assert len(payload[1]["components"][0]["options"]) == 25
    prev, nxt = payload[2]["components"]
    assert prev["disabled"] and not nxt["disabled"]


STRUCTURE = GuildStructure(
    frozenset(), frozenset(),
    roles=tuple((600000000000000000 + i, f"Role {i}") for i in range(1, 61)),
    channels=tuple((700000000000000000 + i, f"chan-{i}", "Cat") for i in range(1, 4)),
)


def test_configure_view_lists_each_setting_with_a_change_button_and_reflects_unsaved_choices():
    cfg = GuildConfig(log_channel_id=700000000000000001, moderator_role_id=600000000000000001,
                      exempt_role_ids=frozenset({600000000000000003, 600000000000000004}))
    payload = admin_ui.configure_view(SESSION, cfg, structure=STRUCTURE).to_components()
    assert [c["type"] for c in payload] == [CONTAINER, ROW]
    buttons = [c for c in walk(payload) if c["type"] == 2]
    assert [ids.parse_admin(b["custom_id"]).action for b in buttons if b["label"] == "Change"] == [
        "pick_logs", "pick_mod", "pick_exempt_roles", "pick_exempt_channels", "pick_promo", "pick_showcase", "trusted"]
    body = "\n".join(c["content"] for c in walk(payload) if c["type"] == TEXT)
    assert "#chan\\-1" in body and "Role 1" in body and "Role 3, Role 4" in body and "Not set" in body
    assert [b["label"] for b in payload[1]["components"]] == ["Save", "Detection Settings", "Notifications", "Back"]
    assert not any(c["type"] in (USER_SELECT, ROLE_SELECT, CHANNEL_SELECT) for c in walk(payload))  # those do not work in direct messages
    pending = admin_ui.configure_view(SESSION, cfg, structure=STRUCTURE, pending={"log_channel_id": 700000000000000002}).to_components()
    text = "\n".join(c["content"] for c in walk(pending) if c["type"] == TEXT)
    assert "#chan\\-2" in text and "unsaved changes" in text


def test_picker_offers_one_page_of_normal_menu_options_and_pages_through_the_rest():
    cfg = GuildConfig(exempt_role_ids=frozenset({600000000000000030}))
    view, shown = admin_ui.picker_view(SESSION, "exempt_roles", cfg, STRUCTURE, {}, 0)
    payload = view.to_components()
    select = next(c for c in walk(payload) if c["type"] == 3)
    assert len(select["options"]) == 25 and len(shown) == 25
    assert select["max_values"] == 25 and select["min_values"] == 0
    assert ids.parse_admin(select["custom_id"]).action == "cfg_exempt_roles"
    assert [(b["label"], b["disabled"]) for b in walk(payload) if b["type"] == 2] == [
        ("Previous", True), ("Next", False), ("Clear", False), ("Done", False)]
    second, shown2 = admin_ui.picker_view(SESSION, "exempt_roles", cfg, STRUCTURE, {}, 1)
    options = next(c for c in walk(second.to_components()) if c["type"] == 3)["options"]
    assert any(o["default"] for o in options) and not (shown & shown2)  # the saved role is ticked on its page
    last, _ = admin_ui.picker_view(SESSION, "exempt_roles", cfg, STRUCTURE, {}, 99)  # a stale page is clamped
    assert any(c["type"] == 3 for c in walk(last.to_components()))
    single, _ = admin_ui.picker_view(SESSION, "logs", GuildConfig(), STRUCTURE, {}, 0)
    one = next(c for c in walk(single.to_components()) if c["type"] == 3)
    assert one["max_values"] == 1 and one["options"][0]["label"] == "#chan-1" and one["options"][0]["description"] == "Cat"
    empty, none_shown = admin_ui.picker_view(SESSION, "logs", GuildConfig(), None, {}, 0)
    assert not any(c["type"] == 3 for c in walk(empty.to_components())) and none_shown == frozenset()


def test_recheck_and_test_result_layouts():
    ok = Report("healthy", (Check("x", "Thing", True, True),))
    text = "\n".join(c["content"] for c in admin_ui.recheck_view(ok, True).to_components()[0]["components"] if c["type"] == TEXT)
    assert "**Status:** Healthy" in text and "Automatic moderation has resumed." in text and "All checks passed." in text
    bad = Report("unhealthy", (Check("x", "Timeout Members Permission", False, True, "missing"),))
    text = "\n".join(c["content"] for c in admin_ui.recheck_view(bad, False).to_components()[0]["components"] if c["type"] == TEXT)
    assert "- Timeout Members Permission (missing)." in text and "resumed" not in text

    outcome = SimulationOutcome(True, detected="art_commission_spam",
                                factors=("Recently created Discord account.", "First message in the server."),
                                automatic="DELETE & MUTE", suggested="BAN")
    text = "\n".join(c["content"] for c in admin_ui.simulation_result_view(outcome).to_components()[0]["components"] if c["type"] == TEXT)
    for expected in ("## Detection Test Result", "**Detected:** Art Commission Spam", "- Recently Created Discord Account.",
                     "**Automatic Action:** DELETE & MUTE", "**Suggested Action:** BAN", "-# Simulation Only. No Actions Performed."):
        assert expected in text, expected
    assert all(c["type"] != ROW for c in admin_ui.simulation_result_view(outcome).to_components())  # no controls remain


def test_every_modal_respects_discords_length_limits():
    """Discord rejects a modal outright, with only a generic error, if any of these is exceeded."""
    from automod import console_ui
    from automod.console import LimitLine

    cfg = GuildConfig()
    built = [
        modals.review_modal(G1, 7, [Action.BAN, Action.KICK], Action.BAN),
        modals.simulation_modal(SESSION),
        modals.detection_modal(SESSION, cfg),
        modals.notifications_modal(SESSION, cfg),
        modals.trusted_modal(SESSION, [510000000000000001]),
        console_ui.rule_modal(SESSION, "offer", ["a phrase"]),
        console_ui.limit_modal(SESSION, "ban", [LimitLine("Per Server, per 10 minutes", 3, 3, 0, 12)]),
    ]
    for modal in built:
        payload = modal.to_dict()
        assert len(payload["title"]) <= 45 and len(payload["custom_id"]) <= 100 and 1 <= len(payload["components"]) <= 5, payload["title"]
        for item in payload["components"]:
            assert len(item["label"]) <= 45, item["label"]
            assert len(item.get("description", "")) <= 100, item["description"]
            inner = item["component"]
            assert len(inner["custom_id"]) <= 100 and len(inner.get("placeholder", "")) <= 100, inner["custom_id"]
            assert len(inner.get("value", "")) <= inner.get("max_length", 4000)


def _flat(payload):
    return [c["content"] for c in walk(payload) if c["type"] == TEXT]


def test_a_test_with_a_user_id_names_that_user_on_the_result_screen():
    found = SimulationOutcome(True, detected="art_commission_spam", factors=("Art or VTuber services mentioned.",),
                              automatic="DELETE", suggested="KICK", notes="Used the real account age.", user_id=530000000000000099, sendable=True)
    body = "\n".join(_flat(admin_ui.simulation_result_view(found, SESSION).to_components()))
    assert "**User:** <@530000000000000099> (530000000000000099)" in body and "Used the real account age." in body
    nothing = SimulationOutcome(True, detected=None, user_id=530000000000000099)
    assert "530000000000000099" in "\n".join(_flat(admin_ui.simulation_result_view(nothing, SESSION).to_components()))
    plain = SimulationOutcome(True, detected="art_commission_spam", automatic="DELETE", suggested="BAN")
    assert "**User:**" not in "\n".join(_flat(admin_ui.simulation_result_view(plain, SESSION).to_components()))


# Channel menus that start with the likely channels and end with Show All Channels.
@pytest.mark.parametrize(("name", "expected"), [
    ("🎨┃art-share", True), ("fan-art", True), ("pics", True), ("Pictures", True), ("artwork", True), ("my-drawings", True),
    ("𝓹𝓲𝓬𝓼", True), ("ｆａｎａｒｔ", True), ("art_gallery", True), ("oc-showcase", True),
    ("general", False), ("party", False), ("heart-emotes", False), ("charts", False), ("cartoons", False), ("articles", False),
    ("", False),
])
def test_art_channel_names_are_recognised_by_whole_words_not_by_chance_letters(name, expected):
    words, stems, _ = admin_ui.SUGGESTIONS["showcase"]
    assert admin_ui.looks_like(name, words, stems) is expected


NAMED = GuildStructure(
    frozenset(), frozenset(), roles=(),
    channels=((1, "general", "Chat"), (2, "🎨┃art-share", "Community"), (3, "pics", "Community"), (4, "memes", "Chat"), (5, "off-topic", "Pictures")),
)


def _select(view):
    return next(c for r in view.to_components() if r["type"] == 1 for c in r["components"] if c["type"] == 3)


def test_a_channel_menu_lists_the_likely_channels_then_show_all_channels_as_its_last_option():
    view, shown = admin_ui.picker_view(SESSION, "showcase", GuildConfig(), NAMED, {}, 0)
    options = _select(view)["options"]
    assert [o["value"] for o in options] == ["2", "3", "5", "all"]  # the category counts too, and Show All is always last
    assert options[-1]["label"] == "Show All Channels" and shown == {2, 3, 5}
    text = str(view.to_components())
    assert "look like art and pictures" in text and "Likely Only" not in text


def test_show_all_channels_lists_everything_in_pages_and_offers_a_way_back():
    view, shown = admin_ui.picker_view(SESSION, "showcase", GuildConfig(), NAMED, {}, 0, show_all=True)
    assert [o["value"] for o in _select(view)["options"]] == ["1", "2", "3", "4", "5"] and shown == {1, 2, 3, 4, 5}
    labels = [b["label"] for r in view.to_components() if r["type"] == 1 for b in r["components"] if b["type"] == 2]
    assert labels == ["Previous", "Next", "Clear", "Likely Only", "Done"]


def test_a_server_with_no_likely_channel_goes_straight_to_the_full_list_and_other_menus_are_unchanged():
    plain = GuildStructure(frozenset(), frozenset(), roles=(), channels=((1, "general", "Chat"), (4, "memes", "Chat")))
    view, shown = admin_ui.picker_view(SESSION, "showcase", GuildConfig(), plain, {}, 0)
    assert [o["value"] for o in _select(view)["options"]] == ["1", "4"] and "Show All" not in str(view.to_components())
    logs, _ = admin_ui.picker_view(SESSION, "logs", GuildConfig(), NAMED, {}, 0)
    assert [o["value"] for o in _select(logs)["options"]] == ["1", "2", "3", "4", "5"]  # a menu for one particular channel is not narrowed


def test_a_narrowed_menu_pages_by_twenty_four_so_show_all_always_fits():
    many = GuildStructure(frozenset(), frozenset(), roles=(), channels=tuple((n, f"art-{n}", "") for n in range(1, 31)))
    first, shown = admin_ui.picker_view(SESSION, "showcase", GuildConfig(), many, {}, 0)
    options = _select(first)["options"]
    assert len(options) == 25 and options[-1]["value"] == "all" and len(shown) == 24
    second, rest = admin_ui.picker_view(SESSION, "showcase", GuildConfig(), many, {}, 1)
    assert len(_select(second)["options"]) == 7 and len(rest) == 6 and not (shown & rest)
