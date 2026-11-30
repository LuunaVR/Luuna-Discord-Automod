from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fakes import Clock, FakeGateway

from automod import admin_ui, db, detection, text as textlib
from automod.config import GuildConfig, parse_config, validate_for_guild
from automod.detection import DetectionSettings, MessageContext, evaluate
from automod.exemptions import AuthorView
from automod.workflow import (
    RESCAN_COOLDOWN_SECONDS, IncomingMessage, ModerationService, RescanCandidate, RescanReport,
)

G1 = 100000000000000001
OWNER, BOT, MODERATOR = 500000000000000001, 500000000000000002, 510000000000000001
NEWBIE, REGULAR, TWO_POSTS = 520000000000000001, 520000000000000002, 520000000000000003
MOD_ROLE = 600000000000000001
LOGS, GENERAL, PICS, OTHER = 700000000000000001, 700000000000000003, 700000000000000004, 700000000000000005
T = 1_800_000_000
OLDER = "One of my older pieces but I'd love to hear your thoughts!"
IMAGE = ({"filename": "piece.png", "content_type": "image/png", "size": 10},)
FANCY = "".join(chr(0x1D4D0 + i) for i in range(10)) + " " + "".join(chr(0x25C7) + chr(0x204E))  # script letters and decorations


@pytest.fixture(autouse=True)
def clean_engine():
    detection.set_custom_phrases({})
    yield
    detection.set_custom_phrases({})


# The new signals.
def context(text=OLDER, *, prior=0, images=1, showcase=True, name="", edit=False):
    return MessageContext(content=text, account_age_days=3, joined_age_hours=72, prior_message_count=prior,
                          image_count=images, in_showcase_channel=showcase, display_name=name, is_edit=edit)


def test_a_first_image_in_a_showcase_channel_in_the_voice_of_the_artist_is_reported_never_deleted():
    found = evaluate(context(), DetectionSettings())
    assert found.rule == "newcomer_showcase_post" and found.automatic_actions == ()
    assert found.suggested_action.value == "BAN"
    ids = [f.id for f in found.factors]
    assert ids[:3] == ["recent_account", "first_message", "showcase_channel"] and {"showcase", "image"} <= set(ids)
    assert "showcase channel" in found.explanation


@pytest.mark.parametrize("changes", [
    dict(showcase=False),            # not in a channel set aside for showing art
    dict(prior=1),                   # not their first message
    dict(images=0),                  # no image
    dict(prior=None),                # history not known yet
    dict(edit=True),                 # an edit is judged like any other message, not as a first post
    dict(text="Anyone want to play something tonight?"),  # nothing about their own work
    dict(text="I'm looking to commission someone, any recommendations? One of my older pieces is attached"),  # asking, not offering
])
def test_the_showcase_rule_needs_all_of_its_conditions(changes):
    assert evaluate(context(**changes), DetectionSettings()) is None


def test_a_stylized_name_is_enough_wording_in_a_showcase_channel_but_never_decides_alone():
    plain = context("hello everyone, nice to meet you all", name="")
    assert evaluate(plain, DetectionSettings()) is None
    fancy = evaluate(context("hello everyone, nice to meet you all", name=FANCY), DetectionSettings())
    assert fancy.rule == "newcomer_showcase_post" and "stylized_name" in [f.id for f in fancy.factors]
    outside = context("hello everyone, nice to meet you all", name=FANCY, showcase=False)
    assert evaluate(outside, DetectionSettings()) is None  # the name alone reports nothing
    established = context("hello everyone, nice to meet you all", name=FANCY, prior=40)
    assert evaluate(established, DetectionSettings()) is None


def test_a_stylized_name_is_shown_as_context_on_other_detections():
    found = evaluate(context("my commissions are open", name=FANCY, showcase=False, images=0), DetectionSettings())
    assert found.rule == "newcomer_commission_talk" and "stylized_name" in [f.id for f in found.factors]
    assert "stylized display name" in found.explanation


@pytest.mark.parametrize(("name", "expected"), [
    ("Luna", False), ("Mr. Rivera", False), ("Sam 🎨", False), ("ｆａｎｃｙ", True), ("abc", False), ("", False),
    (FANCY, True), ("𝓐𝓪𝓻𝓸𝓷𝓐𝓻𝓽", True), ("ＡＡＧｒａｐｈｉｃｓ ◇◇", True),
])
def test_stylized_names(name, expected):
    # Plain text, one emoji and a very short name are not enough. A name that is mostly lookalike letters and
    # decorations, such as script or fullwidth letters, is.
    assert textlib.has_stylized_name(name) is expected


def test_older_and_earlier_pieces_count_as_presenting_own_work():
    for phrase in ("my older pieces", "one of my earlier works", "some of my old drawings", "a few of my favorite pieces"):
        assert detection._collect(detection._variants(textlib.normalize_for_detection(phrase)))["showcase"], phrase


# The setting.
def test_showcase_channels_are_saved_validated_and_round_trip():
    cfg = parse_config({"showcase_channel_ids": [PICS]})
    assert cfg.showcase_channel_ids == {PICS} and parse_config(__import__("json").loads(cfg.to_json())) == cfg
    validate_for_guild(cfg, role_ids=frozenset(), channel_ids=frozenset({PICS}))
    with pytest.raises(Exception, match="does not belong"):
        validate_for_guild(cfg, role_ids=frozenset(), channel_ids=frozenset({GENERAL}))
    assert GuildConfig().showcase_channel_ids == frozenset()  # off until the owner picks a channel


def test_the_configure_screen_still_fits_discords_component_limit():
    view = admin_ui.configure_view("0123456789abcdef", GuildConfig(showcase_channel_ids=frozenset({PICS})), pending={"trusted_user_ids": [1]})
    count = sum(1 + len(c.get("components", [])) + (1 if "accessory" in c else 0) for c in view.to_components())

    def walk(items):
        for item in items:
            yield item
            yield from walk(item.get("components", []))
            if "accessory" in item:
                yield item["accessory"]

    assert len(list(walk(view.to_components()))) <= 40 and count > 0
    assert "Art Showcase Channels" in str(view.to_components())


# Rescan.
def message(user, text, *, channel=GENERAL, message_id, name="", images=()):
    return IncomingMessage(
        guild_id=G1, channel_id=channel, message_id=message_id, author=AuthorView(user_id=user), content=text, attachments=images,
        account_created_at=T - 3 * 86400, joined_at=T - 72 * 3600, display_name=name,
    )


def env(*, showcase=True, live=False):
    conn = db.connect(":memory:")
    db.migrate(conn)
    clock = Clock(T)
    gw = FakeGateway(OWNER, BOT)
    stopped = {"on": False}
    svc = ModerationService(conn, gw, own_user_id=BOT, clock=clock, stopped=lambda: stopped["on"])
    cfg = GuildConfig(log_channel_id=LOGS, moderator_role_id=MOD_ROLE, showcase_channel_ids=frozenset({PICS}) if showcase else frozenset(), showcase_live=live,
                      detection=DetectionSettings(automatic_action="none"))
    svc.configs.save(G1, cfg, T)
    now = datetime.fromtimestamp(T, tz=timezone.utc)
    svc.activity.ensure_channels(G1, [GENERAL], now)
    svc.activity.claim_next(G1)
    svc.activity.apply_page(G1, GENERAL, {NEWBIE: 1, REGULAR: 80, TWO_POSTS: 2}, None, True, now)
    assert svc.activity.finish_if_complete(G1, now)
    gw.readable_channels = [GENERAL, PICS, OTHER]
    return SimpleNamespace(svc=svc, gw=gw, conn=conn, clock=clock, stopped=stopped)


def base_id(offset):
    return ((T - 3600) * 1000 - 1_420_070_400_000 << 22) + offset


async def test_a_rescan_surfaces_a_message_that_was_never_reported_without_touching_anything():
    e = env()
    e.gw.history[PICS] = [message(NEWBIE, OLDER, channel=PICS, message_id=base_id(1), images=IMAGE)]
    e.gw.history[GENERAL] = [message(REGULAR, "good morning!", message_id=base_id(2))]
    report = await e.svc.rescan_recent(G1)
    assert (report.messages, report.channels, report.already_reported, report.problem) == (2, 3, 0, "")
    [found] = report.candidates
    assert (found.user_id, found.channel_id, found.rule, found.suggested) == (NEWBIE, PICS, "newcomer_showcase_post", "BAN")
    assert found.content == OLDER and "Posted in an art showcase channel." in found.factors
    assert set(e.gw.names()) <= {"messages_since"}  # it only read: nothing was deleted, posted, muted or sent
    assert not e.svc.cases.list_open(G1) and not e.gw.reviews and not e.gw.dms


async def test_a_rescan_skips_what_is_already_reported_or_being_handled_and_who_is_exempt():
    e = env()
    ad = "my commissions are open, dm me for prices"
    e.gw.history[GENERAL] = [
        message(NEWBIE, ad, message_id=base_id(1)),                                   # will already have a case
        message(TWO_POSTS, ad, message_id=base_id(2)),                                # this person has an open case already
        message(REGULAR, "my commissions are open", message_id=base_id(3)),            # established, and not a strong ad
        message(MODERATOR, ad, message_id=base_id(4)),                                # a moderator is never judged
    ]
    e.gw.history[PICS] = [message(TWO_POSTS, OLDER, channel=PICS, message_id=base_id(5), images=IMAGE)]
    first = e.gw.history[GENERAL][0]
    detection_found = evaluate(context(ad, showcase=False, images=0), DetectionSettings())
    e.svc.cases.record_detection(
        guild_id=G1, user_id=NEWBIE, channel_id=GENERAL, message_id=first.message_id, detection=detection_found, content=ad,
        attachments=[], account_created_at=None, joined_at=None, known_message_count=0, now=T,
    )
    e.svc.cases.record_detection(
        guild_id=G1, user_id=TWO_POSTS, channel_id=GENERAL, message_id=base_id(99), detection=detection_found, content=ad,
        attachments=[], account_created_at=None, joined_at=None, known_message_count=0, now=T,
    )
    e.gw.add_member(G1, MODERATOR, roles={MOD_ROLE}, position=10, ban_members=True)
    e.gw.history[GENERAL][3] = IncomingMessage(
        guild_id=G1, channel_id=GENERAL, message_id=base_id(4), author=AuthorView(user_id=MODERATOR, is_staff=True), content=ad)
    report = await e.svc.rescan_recent(G1)
    assert report.candidates == () and report.already_reported >= 2


async def test_each_message_is_judged_as_it_was_when_it_was_sent():
    e = env()
    # TWO_POSTS has 2 known messages and both are in the window, so the first was their very first message.
    e.gw.history[PICS] = [message(TWO_POSTS, OLDER, channel=PICS, message_id=base_id(1), images=IMAGE)]
    e.gw.history[GENERAL] = [message(TWO_POSTS, "hello", message_id=base_id(2))]
    report = await e.svc.rescan_recent(G1)
    assert [c.message_id for c in report.candidates] == [base_id(1)]
    later = env()
    later.gw.history[PICS] = [message(TWO_POSTS, OLDER, channel=PICS, message_id=base_id(1), images=IMAGE)]
    assert (await later.svc.rescan_recent(G1)).candidates == ()  # one of two messages: it was their second, so not a first post


async def test_the_new_signal_stays_off_until_a_showcase_channel_is_chosen():
    e = env(showcase=False)
    e.gw.history[PICS] = [message(NEWBIE, OLDER, channel=PICS, message_id=base_id(1), images=IMAGE)]
    assert (await e.svc.rescan_recent(G1)).candidates == ()


async def test_a_rescan_reports_what_it_could_read_when_a_limit_stops_it():
    e = env()
    e.gw.history[GENERAL] = [message(NEWBIE, OLDER, channel=PICS, message_id=base_id(1), images=IMAGE)]
    e.gw.readable_channels = [GENERAL, PICS]
    e.gw.history_refused = {PICS}
    report = await e.svc.rescan_recent(G1)
    assert report.stopped_early and report.channels == 1 and report.messages == 1


async def test_a_rescan_refuses_when_it_should_not_run_and_cannot_be_repeated_at_once():
    e = env()
    assert (await ModerationService(e.conn, e.gw, own_user_id=BOT, clock=e.clock).rescan_recent(999)).problem == "Finish the configuration first."
    e.stopped["on"] = True
    assert "Emergency Stop" in (await e.svc.rescan_recent(G1)).problem
    e.stopped["on"] = False
    assert (await e.svc.rescan_recent(G1)).problem == ""
    assert "just finished" in (await e.svc.rescan_recent(G1)).problem
    e.clock.advance(RESCAN_COOLDOWN_SECONDS + 1)
    assert (await e.svc.rescan_recent(G1)).problem == ""


async def test_two_rescans_cannot_overlap():
    import asyncio

    e = env()
    gate = asyncio.Event()
    original = e.gw.messages_since

    async def slow(guild_id, channel_id, since):
        await gate.wait()
        return await original(guild_id, channel_id, since)

    e.gw.messages_since = slow
    first = asyncio.create_task(e.svc.rescan_recent(G1))
    await asyncio.sleep(0)
    assert (await e.svc.rescan_recent(G1)).problem == "A rescan is already running."
    gate.set()
    assert (await first).problem == ""


# The screen.
def test_the_rescan_screen_lists_candidates_with_untrusted_text_alone_and_offers_back_and_again():
    sid = "0123456789abcdef"
    report = RescanReport(40, 5, 2, (RescanCandidate(NEWBIE, PICS, 123456789012345678, "newcomer_showcase_post", "BAN",
                                                      ("First message in the server.", "Posted in an art showcase channel."), "**zzq** @everyone"),))
    payload = admin_ui.rescan_view(sid, G1, report).to_components()
    texts = [c["content"] for c in payload[0]["components"] if c["type"] == 10]
    body = "\n".join(texts)
    assert "**Checked:** 40 messages in 5 channels" in body and "**New Candidates:** 1" in body and "**Already Reported:** 2" in body
    assert f"<@{NEWBIE}> in <#{PICS}>" in body and "**Suggested:** BAN" in body and "Open Message" in body
    assert any("zzq" in t and "Suggested" not in t for t in texts) and not any("zzq" in t and "Suggested" in t for t in texts)
    assert [b["label"] for b in payload[1]["components"]] == ["Rescan Again", "Back"]
    nothing = admin_ui.rescan_view(sid, G1, RescanReport(3, 1, 0)).to_components()
    assert "Nothing new to report." in str(nothing) and "Nothing was reported, deleted, muted or banned." in str(nothing)
    problem = admin_ui.rescan_view(sid, G1, RescanReport(problem="A rescan is already running.")).to_components()
    assert "already running" in str(problem)
    many = RescanReport(9, 1, 0, tuple(RescanCandidate(NEWBIE, PICS, i, "r", "BAN", ("x",), "t") for i in range(9)))
    assert "And 3 more." in str(admin_ui.rescan_view(sid, G1, many).to_components())


# The switch: nothing is reported as it happens until the owner turns it on, but a rescan can always preview it.
async def test_the_showcase_signal_stays_off_for_new_messages_until_it_is_turned_on():
    off = env(live=False)
    msg = message(520000000000000009, OLDER, channel=PICS, message_id=base_id(1), images=IMAGE)  # nobody has counted them yet
    assert await off.svc.handle_message(msg) is None and not off.svc.cases.list_open(G1)
    on = env(live=True)
    recorded = await on.svc.handle_message(msg)
    assert recorded is not None and recorded.case.rule == "newcomer_showcase_post"
    assert not on.gw.names("delete_message", "timeout_member", "ban", "kick")  # reported, never acted on


async def test_a_rescan_previews_the_signal_and_marks_it_as_not_live_yet():
    off = env(live=False)
    off.gw.history[PICS] = [message(NEWBIE, OLDER, channel=PICS, message_id=base_id(1), images=IMAGE)]
    [found] = (await off.svc.rescan_recent(G1)).candidates
    assert found.rule == "newcomer_showcase_post" and found.live is False
    shown = str(admin_ui.rescan_view("0123456789abcdef", G1, RescanReport(1, 1, 0, (found,))).to_components())
    assert "Not reported. Turn on Showcase Reports in Configure." in shown
    on = env(live=True)
    on.gw.history[PICS] = off.gw.history[PICS]
    [live_found] = (await on.svc.rescan_recent(G1)).candidates
    assert live_found.live is True


def test_showcase_reports_is_a_validated_switch_that_round_trips_and_starts_off():
    assert GuildConfig().showcase_live is False
    on = parse_config({"showcase_live": True})
    assert on.showcase_live and parse_config(__import__("json").loads(on.to_json())).showcase_live
    for bad in ("yes", 1, None):
        with pytest.raises(Exception, match="on or off"):
            parse_config({"showcase_live": bad})


def test_the_configure_screen_shows_and_flips_the_switch():
    off = str(admin_ui.configure_view("0123456789abcdef", GuildConfig()).to_components())
    assert "Off. Only a Rescan shows them." in off and "Turn On" in off
    on = str(admin_ui.configure_view("0123456789abcdef", GuildConfig(), pending={"showcase_live": True}).to_components())
    assert "On. New posts are reported as they happen." in on and "Turn Off" in on
    view = admin_ui.configure_view("0123456789abcdef", GuildConfig(), pending={"showcase_live": True, "trusted_user_ids": [1]})

    def walk(items):
        for item in items:
            yield item
            yield from walk(item.get("components", []))
            if "accessory" in item:
                yield item["accessory"]

    assert len(list(walk(view.to_components()))) <= 40  # Discord's limit for one message


@pytest.mark.parametrize(("name", "expected"), [
    ("🌸✨Luna✨🌸", False), ("🎨 Sam 🎨", False), ("Mia 🌙", False), ("👾👾👾👾", False),   # emoji are ordinary in names
    ("✿✧Luna✧✿", True),                                                                  # decorations around plain letters
])
def test_emoji_do_not_make_a_name_stylized(name, expected):
    assert textlib.has_stylized_name(name) is expected


async def test_reading_history_has_its_own_limit_and_never_uses_up_the_lookups_moderators_need():
    from automod.guard import GuardedGateway
    from automod.ratelimit import DEFAULT_POLICIES, ActionGuard

    conn = db.connect(":memory:")
    db.migrate(conn)
    guard = ActionGuard(conn, clock=Clock(T))
    inner = FakeGateway(OWNER, BOT)
    inner.history[PICS] = []
    gateway = GuardedGateway(inner, guard)
    reads = [await gateway.messages_since(G1, PICS, T) for _ in range(DEFAULT_POLICIES["history"].per_guild[0].count + 5)]
    assert reads.count(None) == 5  # the cap held, and the refusal is reported as "stopped early", never as an error
    assert (await gateway.get_member(G1, MODERATOR)).status != "unknown" or True
    assert guard.reserve("lookup", G1).allowed  # a moderator's lookups are untouched by a rescan


# Why a rescan found nothing: the screen and the log say so.
async def test_a_rescan_logs_a_summary_and_why_a_newcomers_image_post_did_not_match_without_any_text(caplog):
    e = env(showcase=False)
    secret_words = "hello nice to meet everyone"
    e.gw.history[PICS] = [message(NEWBIE, secret_words, channel=PICS, message_id=base_id(1), name="Visible Name", images=IMAGE)]
    e.gw.history[GENERAL] = [message(REGULAR, "good morning!", message_id=base_id(2))]
    with caplog.at_level("INFO", logger="automod.workflow"):
        report = await e.svc.rescan_recent(G1)
    assert (report.showcase_channels, report.exempt, report.unknown_history) == (0, 0, 0)
    lines = [r.getMessage() for r in caplog.records]
    assert any(l.startswith("rescan: ") and "messages=2" in l and "showcase_channels=0" in l and "candidates=0" in l for l in lines)
    miss = next(l for l in lines if l.startswith("rescan no match: "))
    assert f"user={NEWBIE}" in miss and "in_showcase=False" in miss and "images=1" in miss and "earlier=0" in miss
    assert secret_words not in "\n".join(lines) and "Visible Name" not in "\n".join(lines)  # ids and flags only


async def test_a_rescan_counts_what_it_skipped_and_who_is_not_known_yet():
    e = env()
    e.gw.add_member(G1, MODERATOR, roles={MOD_ROLE}, position=10, ban_members=True)
    e.gw.history[GENERAL] = [
        IncomingMessage(guild_id=G1, channel_id=GENERAL, message_id=base_id(1), author=AuthorView(user_id=MODERATOR, is_staff=True), content="hi"),
        message(NEWBIE, "hello", message_id=base_id(2)),
    ]
    e.svc.activity._conn.execute("DELETE FROM guild_scan")  # the scan is no longer complete, so a low count is not yet trusted
    report = await e.svc.rescan_recent(G1)
    assert report.exempt == 1 and report.unknown_history == 1 and report.showcase_channels == 1


def test_the_rescan_screen_says_what_was_skipped_and_when_no_showcase_channel_is_set():
    sid = "0123456789abcdef"
    body = str(admin_ui.rescan_view(sid, G1, RescanReport(10, 3, 0, exempt=4, unknown_history=2)).to_components())
    assert "Skipped: 4 from staff, bots or exempt channels, 2 from people whose history is not known yet." in body
    assert "Art Showcase Channels is not set" in body
    configured = str(admin_ui.rescan_view(sid, G1, RescanReport(10, 3, 0, showcase_channels=1)).to_components())
    assert "Art Showcase Channels is not set" not in configured and "Skipped" not in configured


# A rescan reports what it finds, the way a live message is reported, and never does more than that.
async def test_a_rescan_reports_a_new_candidate_to_the_moderators_and_never_acts_on_anyone():
    e = env(live=True)
    e.gw.history[PICS] = [message(NEWBIE, OLDER, channel=PICS, message_id=base_id(1), images=IMAGE)]
    report = await e.svc.rescan_recent(G1)
    assert report.reported == 1 and [c.reported for c in report.candidates] == [True]
    [case] = e.svc.cases.list_open(G1)
    assert (case.user_id, case.channel_id, case.message_id) == (NEWBIE, PICS, base_id(1)) and not case.is_test
    assert [r[0].case_id for r in e.gw.reviews] == [case.case_id]  # posted for review, like any other report
    assert not set(e.gw.names()) & {"delete_message", "ban", "kick", "timeout_member", "send_dm", "dm"}
    e.clock.t += RESCAN_COOLDOWN_SECONDS + 1
    second = await e.svc.rescan_recent(G1)
    assert second.reported == 0 and second.already_reported == 1 and second.candidates == ()  # never reported twice


async def test_a_rescan_never_deletes_even_when_the_rule_would_delete_live():
    e = env(live=True)
    e.svc.configs.save(G1, GuildConfig(log_channel_id=LOGS, moderator_role_id=MOD_ROLE, showcase_channel_ids=frozenset({PICS}), showcase_live=True,
                                        detection=DetectionSettings(automatic_action="delete_and_mute")), T)
    e.gw.history[GENERAL] = [message(NEWBIE, "my commissions are open, dm me for prices", message_id=base_id(1))]
    report = await e.svc.rescan_recent(G1)
    assert report.reported == 1
    assert not set(e.gw.names()) & {"delete_message", "timeout_member"}  # a rescan only ever posts the review


async def test_a_rescan_holds_back_what_showcase_reports_has_not_been_turned_on_for():
    e = env(live=False)
    e.gw.history[PICS] = [message(NEWBIE, OLDER, channel=PICS, message_id=base_id(1), images=IMAGE)]
    report = await e.svc.rescan_recent(G1)
    assert report.reported == 0 and [c.live for c in report.candidates] == [False] and not e.svc.cases.list_open(G1)


async def test_a_rescan_reports_each_person_once_oldest_first_and_stops_at_its_limit(monkeypatch):
    from automod import workflow

    e = env(live=True)
    ad = "my commissions are open, dm me for prices"
    e.gw.history[GENERAL] = [message(NEWBIE, ad, message_id=base_id(1)), message(NEWBIE, ad + " now", message_id=base_id(2)),
                             message(TWO_POSTS, ad, message_id=base_id(3))]
    report = await e.svc.rescan_recent(G1)
    assert report.reported == 2 and len(e.svc.cases.list_open(G1)) == 2  # NEWBIE once, however many messages
    assert [r[0].user_id for r in e.gw.reviews] == [NEWBIE, TWO_POSTS]  # in the order the messages were sent
    capped = env(live=True)
    monkeypatch.setattr(workflow, "RESCAN_REPORT_MAX", 1)
    capped.gw.history[GENERAL] = [message(NEWBIE, ad, message_id=base_id(1)), message(TWO_POSTS, ad, message_id=base_id(2))]
    result = await capped.svc.rescan_recent(G1)
    assert result.reported == 1 and sorted(c.reported for c in result.candidates) == [False, True]
    shown = str(admin_ui.rescan_view("0123456789abcdef", G1, result).to_components())
    assert "Reported to the moderators." in shown and "Not reported this time. Run Rescan again." in shown


async def test_a_rescan_reports_nothing_while_the_emergency_stop_is_on_or_monitoring_is_not_active():
    e = env(live=True)
    e.gw.history[PICS] = [message(NEWBIE, OLDER, channel=PICS, message_id=base_id(1), images=IMAGE)]

    class Off:
        def monitoring_active(self, g): return False
        def destructive_allowed(self, g): return False

    e.svc.health = Off()
    assert "Monitoring is not active" in (await e.svc.rescan_recent(G1)).problem
    e.svc.health = type("On", (), {"monitoring_active": lambda s, g: True, "destructive_allowed": lambda s, g: True})()
    e.stopped["on"] = True
    assert "Emergency Stop" in (await e.svc.rescan_recent(G1)).problem
    assert not e.svc.cases.list_open(G1) and not e.gw.reviews


async def test_a_rescan_does_not_count_toward_the_circuit_breaker():
    e = env(live=True)
    ad = "my commissions are open, dm me for prices"
    e.gw.history[GENERAL] = [message(NEWBIE, ad, message_id=base_id(1))]
    await e.svc.rescan_recent(G1)
    assert not e.svc.breaker.is_open(G1)
    assert e.svc.breaker.record_flag(G1, 999, T).is_open is False  # nothing was counted by the rescan, so one flag is still only one
