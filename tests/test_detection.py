import pytest
from hypothesis import given, settings, strategies as st

from automod import detection as d
from automod.detection import DetectionSettings, MessageContext, Outcome, SuggestedAction, evaluate

SAMPLE_AD = """💜✨ BRING YOUR VTUBER DREAM TO LIFE! ✨💜

Looking for a cute, unique, and fully customized VTuber model? Your dream character deserves to come to life! 💕

Check out this adorable anime style VTuber design. Every little detail adds personality and makes this model stand out! 🦋

Whether you're planning to start your VTubing journey, upgrade your current avatar, or create a completely new online identity, now is the perfect time to get your dream model!

**SPECIAL OFFER...! (As Black Friday is almost here)**

> Anyone who books a commission slot during this Black Friday sale will receive an EXTRA SPECIAL DISCOUNT
𝐃𝐌 𝐌𝐄 𝐍𝐎𝐖 𝐓𝐎 𝐁𝐎𝐎𝐊 𝐘𝐎𝐔𝐑 𝐒𝐋𝐎𝐓 😀

Black Friday offer is available for a limited time, so grab your discounted slot before the sale ends!"""

# A brand new member, and a long time lurker with an old account who never spoke.
NEW = dict(account_age_days=2, joined_age_hours=0.1, prior_message_count=0)
LURKER = dict(account_age_days=2000, joined_age_hours=24 * 90, prior_message_count=0)
FEW = dict(account_age_days=900, joined_age_hours=24 * 400, prior_message_count=4)
OLD = dict(account_age_days=900, joined_age_hours=24 * 400, prior_message_count=500)
UNKNOWN = dict(account_age_days=900, joined_age_hours=24 * 400, prior_message_count=None)


AUTO = DetectionSettings(automatic_action="delete_and_mute")  # delete and mute, the strictest choice. The default only deletes.


def run(content, **ctx):
    return evaluate(MessageContext(content=content, **ctx), AUTO)


def test_sample_ad_from_new_account_triggers_intervention():
    result = run(SAMPLE_AD, **NEW)
    assert result is not None
    assert result.outcome is Outcome.INTERVENE
    assert result.automatic_actions == ("delete", "mute")
    assert result.suggested_action is SuggestedAction.BAN
    ids = {f.id for f in result.factors}
    assert {"recent_account", "recent_join", "first_message", "offer", "promo", "dm", "stylized"} <= ids
    assert any("book" in p and "slot" in p for p in result.matched_phrases)
    assert any("dm me" in p for p in result.matched_phrases)


def test_lurker_with_old_account_is_treated_as_new():
    result = run(SAMPLE_AD, **LURKER)
    assert result is not None
    assert result.outcome is Outcome.INTERVENE
    assert result.suggested_action is SuggestedAction.KICK  # old account: kick preferred over ban
    ids = {f.id for f in result.factors}
    assert "first_message" in ids and "recent_account" not in ids and "recent_join" not in ids


@pytest.mark.parametrize(
    ("age_days", "expected"),
    [(0, SuggestedAction.BAN), (2, SuggestedAction.BAN), (59.9, SuggestedAction.BAN),
     (60, SuggestedAction.KICK), (61, SuggestedAction.KICK), (4000, SuggestedAction.KICK),
     (None, SuggestedAction.BAN)],
)
def test_kick_is_suggested_for_accounts_two_months_or_older(age_days, expected):
    ctx = dict(account_age_days=age_days, joined_age_hours=24 * 90, prior_message_count=0)
    for message in (SAMPLE_AD, "commissions are open", "check out my new art! link in my bio"):
        result = run(message, **ctx)
        assert result is not None and result.suggested_action is expected, message


def test_kick_age_threshold_is_configurable():
    ctx = MessageContext(content="commissions are open", account_age_days=20, prior_message_count=0)
    assert evaluate(ctx).suggested_action is SuggestedAction.BAN
    assert evaluate(ctx, DetectionSettings(kick_suggestion_account_days=10)).suggested_action is SuggestedAction.KICK


def test_established_and_reporting_users_are_never_given_kick_or_ban():
    old_account = dict(account_age_days=4000, joined_age_hours=9999)
    assert run(SAMPLE_AD, prior_message_count=500, **old_account).suggested_action is SuggestedAction.WARN
    reported = run("this spammer sent me: commissions are open, dm me to book your slot, special discount",
                   prior_message_count=0, **old_account)
    assert reported.suggested_action is SuggestedAction.WARN


def test_ad_hidden_inside_blockquote_is_still_judged():
    quoted = "\n".join("> " + line for line in SAMPLE_AD.split("\n"))
    result = run(quoted, **NEW)
    assert result is not None and result.outcome is Outcome.INTERVENE


def test_reporting_with_quoted_spam_is_not_detected():
    reported = "reporting this spammer:\n" + "\n".join("> " + line for line in SAMPLE_AD.split("\n"))
    assert run(reported, **NEW) is None


def test_fenced_quote_is_ignored():
    assert run("is this legit?\n```\n" + SAMPLE_AD + "\n```", **NEW) is None


def test_established_member_gets_review_only_and_no_ban_suggestion():
    result = run(SAMPLE_AD, **OLD)
    assert result is not None
    assert result.outcome is Outcome.REVIEW
    assert result.automatic_actions == ()
    assert result.suggested_action is SuggestedAction.WARN
    assert not {"first_message", "early_message", "recent_account", "recent_join"} & {f.id for f in result.factors}


def test_unknown_history_is_never_treated_as_new():
    result = run(SAMPLE_AD, **UNKNOWN)
    assert result is not None and result.outcome is Outcome.REVIEW
    assert result.suggested_action is SuggestedAction.WARN
    assert not {"first_message", "early_message"} & {f.id for f in result.factors}
    # Unknown history also means no newcomer only rules.
    assert run("commissions are open", **UNKNOWN) is None
    assert run("check out my new art, link in my bio", **UNKNOWN) is None


def test_account_age_alone_never_triggers():
    for text in ["hello everyone, just joined!", "love this stream", "what game is this?"]:
        assert run(text, **NEW) is None
        assert run(text, **LURKER) is None


# Newcomers are held to a stricter standard than established members.
@pytest.mark.parametrize(
    "message",
    [
        "commissions are open",
        "my commissions are open for the next week",
        "Taking commissions! thanks for looking",
        "slots available, open for commissions",
    ],
)
def test_newcomer_commission_talk_is_reported_with_kick_suggestion_for_old_accounts(message):
    result = run(message, **LURKER)
    assert result is not None
    assert result.rule == "newcomer_commission_talk"
    assert result.outcome is Outcome.INTERVENE and result.automatic_actions == ("delete", "mute")
    assert result.suggested_action is SuggestedAction.KICK
    # The same message from a brand new account suggests a ban.
    assert run(message, **NEW).suggested_action is SuggestedAction.BAN
    assert run(message, **OLD) is None


@pytest.mark.parametrize(
    "message",
    [
        "check out my new art! link in my bio",
        "just finished this drawing of my oc, more on my profile",
        "I made this illustration, follow me on twitter",
        "my latest artwork, portfolio in my bio",
        "new art, check my bio for more",
    ],
)
def test_newcomer_art_promotion_without_selling_words_is_reported(message):
    result = run(message, **LURKER)
    assert result is not None
    assert result.rule == "newcomer_art_promotion"
    assert result.outcome is Outcome.REVIEW and result.automatic_actions == ()
    assert result.suggested_action is SuggestedAction.KICK
    assert run(message, **NEW).suggested_action is SuggestedAction.BAN
    assert run(message, **OLD) is None
    assert run(message, **UNKNOWN) is None


def test_discussion_wording_does_not_excuse_a_newcomer_art_post():
    result = run("I just finished my new art, link in my bio", **LURKER)
    assert result is not None and result.rule == "newcomer_art_promotion"


def test_few_previous_messages_still_counts_as_newcomer():
    result = run("commissions are open", **FEW)
    assert result is not None and result.suggested_action is SuggestedAction.KICK
    assert "early_message" in {f.id for f in result.factors}
    assert "little previous activity" in result.explanation


@pytest.mark.parametrize(
    "message",
    [
        "i love art, drawing is so relaxing",
        "the artist who made this is amazing",
        "vtubers are so cool, anyone watched the new debut?",
        "commissions can take a long time, be patient with artists",
        "I got my new VTuber model from my friend and I love it",
        "art by someone else, check them out",
        "what is everyone playing tonight?",
        "that stream was so good, the art style is gorgeous",
    ],
)
def test_legitimate_art_talk_is_not_detected(message):
    assert run(message, **NEW) is None
    assert run(message, **LURKER) is None


@pytest.mark.parametrize(
    "message",
    [
        "I'm looking for an artist to draw my oc, my budget is $50, dm me",
        "anyone know a good artist for emotes? I can pay",
        "looking to commission a vtuber model, can someone recommend an artist?",
        "are your commissions open? I would love an avatar",
        "does anyone know when commissions open again?",
        "I want to commission someone for overlays, my budget is $100",
        "looking for a vtuber model that fits my stream, any suggestions? dm me links",
    ],
)
def test_users_requesting_artwork_are_not_detected(message):
    assert run(message, **NEW) is None


@pytest.mark.parametrize(
    "message",
    [
        "commissions are open! dm me to book a slot, prices start at $20",
        "Custom emotes and overlays, special offer 20% off this week, DM me!",
        "Need an avatar? Limited time discount on custom avatars, dm me now",
    ],
)
def test_varied_phrasing_is_detected(message):
    assert run(message, **NEW) is not None


def test_a_short_offer_from_a_newcomer_suggests_ban_and_is_deleted():
    result = run("Commissions open, dm me", **NEW)
    assert result is not None
    assert result.rule == "moderate_commission_ad"
    assert result.outcome is Outcome.INTERVENE
    assert result.automatic_actions == ("delete", "mute")  # the helper uses the delete and mute choice
    assert result.suggested_action is SuggestedAction.BAN


def test_established_members_need_a_strong_ad():
    for text in ["commissions are open", "Commissions open, dm me"]:
        assert run(text, **OLD) is None


def test_generic_words_alone_never_trigger():
    for text in ["art", "artist", "commissions", "VTuber", "commission art vtuber model emote overlay", "dm me", "special offer today"]:
        assert run(text, **NEW) is None


def test_unicode_obfuscation_is_still_detected():
    fancy = "𝐂𝐨𝐦𝐦𝐢𝐬𝐬𝐢𝐨𝐧𝐬 𝐚𝐫𝐞 𝐨𝐩𝐞𝐧! 𝐝𝐦 𝐦𝐞 𝐭𝐨 𝐛𝐨𝐨𝐤 𝐲𝐨𝐮𝐫 𝐬𝐥𝐨𝐭, 𝐝𝐢𝐬𝐜𝐨𝐮𝐧𝐭 𝐭𝐡𝐢𝐬 𝐰𝐞𝐞𝐤"
    result = run(fancy, **NEW)
    assert result is not None
    assert "stylized" in {f.id for f in result.factors}


def test_zero_width_and_spaced_letter_obfuscation_is_detected():
    zw = chr(0x200B)
    zero_width = f"c{zw}ommissions o{zw}pen, book your slot, d{zw}m me, 20% off"
    assert run(zero_width, **NEW) is not None
    spaced = "commissions open! b o o k your slot, d m  m e, special discount"
    assert run(spaced, **NEW) is not None
    leet = "c0mmissions 0pen, b00k your slot, special offer, dm me"
    assert run(leet, **NEW) is not None


def test_stylized_unicode_does_not_cause_detection():
    assert run("𝐇𝐞𝐥𝐥𝐨 𝐞𝐯𝐞𝐫𝐲𝐨𝐧𝐞, 𝐥𝐨𝐯𝐞 𝐭𝐡𝐢𝐬 𝐠𝐚𝐦𝐞", **NEW) is None


def test_edits_follow_setting():
    ctx = MessageContext(content=SAMPLE_AD, is_edit=True, **NEW)
    assert evaluate(ctx) is not None
    assert evaluate(ctx, DetectionSettings(monitor_edits=False)) is None


def test_established_user_monitoring_can_be_disabled():
    ctx = MessageContext(content=SAMPLE_AD, **OLD)
    assert evaluate(ctx, DetectionSettings(monitor_established=False)) is None
    assert evaluate(MessageContext(content=SAMPLE_AD, **NEW), DetectionSettings(monitor_established=False)) is not None


def test_automatic_intervention_can_be_withheld_by_health_state():
    result = evaluate(MessageContext(content=SAMPLE_AD, **NEW), automatic_allowed=False)
    assert result is not None
    assert result.outcome is Outcome.REVIEW and result.automatic_actions == ()
    assert result.suggested_action is SuggestedAction.BAN


def test_established_threshold_is_configurable():
    ctx = MessageContext(content=SAMPLE_AD, account_age_days=900, joined_age_hours=9999, prior_message_count=30)
    assert evaluate(ctx).outcome is Outcome.REVIEW
    assert evaluate(ctx).suggested_action is SuggestedAction.WARN
    stricter = evaluate(ctx, DetectionSettings(established_message_count=100))
    assert stricter.outcome is Outcome.INTERVENE and stricter.suggested_action is SuggestedAction.KICK  # account is 900 days old


def test_explanation_only_mentions_present_factors():
    result = run(SAMPLE_AD, **NEW)
    assert result.explanation.startswith("The user advertised paid art commissions in their first message shortly after joining.")
    assert "recently created account" in result.explanation
    assert "requests for direct messages" in result.explanation
    lurker = run(SAMPLE_AD, **LURKER)
    assert "first message" in lurker.explanation
    assert "recently created account" not in lurker.explanation
    assert "shortly after joining" not in lurker.explanation
    older = run(SAMPLE_AD, **OLD)
    assert "first message" not in older.explanation and "little previous activity" not in older.explanation


def test_art_promotion_explanation_does_not_claim_commissions():
    result = run("check out my new art! link in my bio", **LURKER)
    assert result.explanation.startswith("The user promoted their own artwork in their first message.")
    assert "commission" not in result.explanation
    assert "pricing" not in result.explanation


def test_no_pricing_means_no_pricing_claim():
    result = run("commissions are open! dm me to book your slot, special discount", **NEW)
    assert "pricing" not in result.explanation
    assert "pricing" not in {f.id for f in result.factors}


def test_report_wording_downgrades_even_strong_ads_to_review():
    result = run("this spammer sent me: commissions are open, dm me to book your slot, special discount", **NEW)
    assert result is not None
    assert result.outcome is Outcome.REVIEW
    assert "mitigating" in {f.id for f in result.factors}
    assert result.suggested_action is SuggestedAction.WARN


def test_stored_detection_roundtrips_without_reevaluation():
    result = run(SAMPLE_AD, **NEW)
    assert d.Detection.from_dict(result.to_dict()) == result
    assert result.rules_version == d.RULES_VERSION


def test_matched_phrases_are_bounded_and_unique():
    result = run(SAMPLE_AD * 3, **NEW)
    assert len(result.matched_phrases) <= d.MAX_PHRASES
    assert len(set(result.matched_phrases)) == len(result.matched_phrases)
    assert all(len(p) <= d.MAX_PHRASE_LENGTH for p in result.matched_phrases)


def test_raw_content_is_not_modified():
    content = SAMPLE_AD
    run(content, **NEW)
    assert content == SAMPLE_AD


def test_oversized_and_pathological_input_is_fast_and_safe():
    import time

    nasty = ["a " * 200000, "(" * 50000, "dm " * 100000, "commissions open " * 20000, ("a" * 7 + " ") * 50000, "> " * 100000,
             "check out my " * 20000, "link in my bio " * 20000]
    start = time.perf_counter()
    for payload in nasty:
        run(payload, **NEW)
    assert time.perf_counter() - start < 5


@settings(max_examples=300, deadline=None)
@given(st.text(max_size=3000))
def test_evaluate_never_raises_on_arbitrary_text(content):
    result = run(content, **NEW)
    if result is not None:
        assert result.matched_phrases is not None and result.explanation


# Simulation inputs for the Test modal.
def test_simulation_inputs_are_validated():
    good = d.parse_simulation_inputs("hello", "2", "0.5", "0")
    assert good.value is not None and not good.errors
    for args in [("", "2", "1", "0"), ("x", "-1", "1", "0"), ("x", "abc", "1", "0"), ("x", "1", "1", "1.5"),
                 ("x", "99999", "1", "0"), ("x", "1", "1", "999999999"), ("x" * 5000, "1", "1", "0")]:
        bad = d.parse_simulation_inputs(*args)
        assert bad.value is None and bad.errors, args


def test_simulation_uses_production_engine():
    sim = d.parse_simulation_inputs(SAMPLE_AD, "2", "0", "0").value
    result = d.simulate(sim)
    assert result is not None and result.outcome is Outcome.INTERVENE
    assert {f.id for f in result.factors} >= {"recent_account", "first_message", "offer", "dm"}
    # The same message from a member with plenty of history is not given a ban suggestion.
    veteran = d.parse_simulation_inputs(SAMPLE_AD, "2", "0", "500").value
    assert d.simulate(veteran).suggested_action is SuggestedAction.WARN


# What happens straight away is decided by who is speaking.
def test_by_default_a_newcomer_clearly_offering_commissions_is_deleted_but_not_muted():
    for message in ("commissions are open", "my commissions are open for the next week", "Taking commissions! thanks for looking",
                    "Commissions open, dm me", SAMPLE_AD):
        result = evaluate(MessageContext(content=message, **NEW))
        assert result.outcome is Outcome.INTERVENE and result.automatic_actions == ("delete",), message
        assert result.suggested_action is SuggestedAction.BAN  # moderators are still alerted and still decide
    assert DetectionSettings().automatic_action == "delete"


def test_the_automatic_action_setting_chooses_what_happens():
    ad = MessageContext(content="my commissions are open!", **NEW)
    assert evaluate(ad, DetectionSettings(automatic_action="none")).automatic_actions == ()
    assert evaluate(ad, DetectionSettings(automatic_action="none")).outcome is Outcome.REVIEW
    assert evaluate(ad, DetectionSettings(automatic_action="delete")).automatic_actions == ("delete",)
    assert evaluate(ad, DetectionSettings(automatic_action="delete_and_mute")).automatic_actions == ("delete", "mute")
    assert evaluate(ad, DetectionSettings(automatic_action="nonsense")).automatic_actions == ()  # an unknown value never acts


def test_only_clear_seller_offers_are_ever_deleted():
    on = DetectionSettings(automatic_action="delete_and_mute")
    never = [
        "check out my new art! link in my bio",  # showing art is reported, not deleted
        "Looking for a new avatar for your stream? dm me for pricing",  # no commission offer
        "I just commissioned this from my friend, her commissions are open!",  # a buyer showing off what they paid for
        "are your commissions open? I would love an avatar",  # a question from a buyer
        "I'm looking to commission an artist, my budget is $50",  # a buyer
    ]
    for message in never:
        result = evaluate(MessageContext(content=message, **NEW), on)
        assert result is None or result.automatic_actions == (), message
    assert evaluate(MessageContext(content=SAMPLE_AD, **OLD), on).automatic_actions == ()  # established members
    assert evaluate(MessageContext(content=SAMPLE_AD, **UNKNOWN), on).automatic_actions == ()  # unknown history
    reported = evaluate(MessageContext(content="this spammer sent me: commissions are open, dm me to book your slot, special discount", **NEW), on)
    assert reported.outcome is Outcome.REVIEW and reported.automatic_actions == ()  # reporting spam is never deleted


def test_a_buyer_showing_what_they_commissioned_is_not_even_reported():
    for message in ("I commissioned this from my friend, her commissions are open!", "commissioned by a friend, so happy with it"):
        assert evaluate(MessageContext(content=message, **NEW)) is None


# Image only first messages.
IMG = dict(image_count=1)


@pytest.mark.parametrize("caption", ["", "   ", "hi", "check this", "\U0001f60d\U0001f60d"])
def test_an_image_only_first_message_is_reported_but_never_deleted(caption):
    result = evaluate(MessageContext(content=caption, **NEW, **IMG), AUTO)
    assert result is not None and result.rule == "newcomer_image_post"
    assert result.outcome is Outcome.REVIEW and result.automatic_actions == ()  # even with automatic deletion switched on
    assert result.suggested_action is SuggestedAction.BAN and result.matched_phrases == ()
    assert [f.id for f in result.factors if f.kind == "content"] == ["image_only"]
    assert "first message" in result.explanation and "only an image" in result.explanation


def test_image_only_posts_follow_the_same_kick_or_ban_rule_and_describe_only_what_is_present():
    old = evaluate(MessageContext(content="", account_age_days=400, joined_age_hours=24 * 90, prior_message_count=0, **IMG))
    assert old.suggested_action is SuggestedAction.KICK
    assert "recently created" not in old.explanation and "shortly after joining" not in old.explanation
    new = evaluate(MessageContext(content="", **NEW, **IMG))
    assert "shortly after joining" in new.explanation and "recently created account" in new.explanation


def test_only_a_first_message_that_is_only_an_image_counts():
    assert evaluate(MessageContext(content="", account_age_days=2, joined_age_hours=1, prior_message_count=3, **IMG)) is None
    assert evaluate(MessageContext(content="", **OLD, **IMG)) is None
    assert evaluate(MessageContext(content="", **UNKNOWN, **IMG)) is None  # unknown history is never treated as new
    assert evaluate(MessageContext(content="", **NEW)) is None  # no image, no text: nothing to judge
    assert evaluate(MessageContext(content="here is a long caption that explains the picture", **NEW, **IMG)) is None
    assert evaluate(MessageContext(content="", is_edit=True, **NEW, **IMG)) is None
    assert evaluate(MessageContext(content="", **NEW, **IMG), DetectionSettings(monitor_established=False)) is not None


def test_an_image_with_an_advertisement_caption_is_still_judged_as_an_advertisement():
    caption = "commissions are open! dm me to book your slot, special discount"
    result = evaluate(MessageContext(content=caption, **NEW, **IMG), AUTO)
    assert result.rule == "strong_commission_ad" and result.automatic_actions == ("delete", "mute")
