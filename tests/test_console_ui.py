import re
from types import SimpleNamespace

import discord
import pytest
from test_runtime import interaction  # the same fake interaction used for the other admin flows

from automod import console_ui, db, detection, ids
from automod.bot import AutoModClient
from automod.config import AppSettings
from automod.console import CATEGORY_LABELS, KIND_LABELS, LimitLine, LogPage, Status
from automod.detection import MessageContext, evaluate

MAINTAINER, OWNER_USER, STRANGER = 510000000000000001, 510000000000000002, 510000000000000003
SESSION = "0123456789abcdef"
NEW = dict(account_age_days=2, joined_age_hours=1, prior_message_count=0)
TEXT, CONTAINER, ROW = 10, 17, 1
MENTION = re.compile("(?<!" + re.escape(chr(92)) + ")<[@#][!&]?[0-9]+>|@everyone|@here")


@pytest.fixture(autouse=True)
def clean_engine():
    detection.set_custom_phrases({})
    yield
    detection.set_custom_phrases({})


def texts(payload):
    out = []
    for item in payload:
        if item["type"] == TEXT:
            out.append(item["content"])
        elif item["type"] == CONTAINER:
            out += [c["content"] for c in item["components"] if c["type"] == TEXT]
    return out


def components(payload):
    for item in payload:
        yield item
        yield from components(item.get("components", []))


def status(**kw):
    base = dict(version="1.2.3", schema=7, uptime_seconds=7200, configured_servers=1, active_servers=1, breaker_open=0,
                paused=[], backups=3, newest_backup_age=3600, log_bytes=2048, database_bytes=3 * 1024 * 1024, queued_notices=0,
                updater=None)
    base.update(kw)
    return Status(**base)


# Screens.
def test_home_screen_layout_and_buttons():
    payload = console_ui.home_view(SESSION, status(), owns_servers=True).to_components()
    assert [c["type"] for c in payload] == [CONTAINER, ROW, ROW]
    body = "\n".join(texts(payload))
    for expected in ("## Automated Moderation", "**Maintainer Console**", "**Version:** 1.2.3", "**Servers:** 1 Configured, 1 Active",
                     "**Running For:** 2 hours", "No restart is needed"):
        assert expected in body, expected
    first, second = (r["components"] for r in payload[1:])
    assert [(b["label"], b["style"]) for b in first] == [("Status", 1), ("Rules", 2), ("Limits", 2), ("Logs", 2)]
    assert [b["label"] for b in second] == ["Servers", "Emergency Stop"]
    assert all(ids.parse_admin(b["custom_id"]).session == SESSION for b in first + second)
    assert len(console_ui.home_view(SESSION, status(), owns_servers=False).to_components()) == 3  # the stop is always there


def test_status_screen_reports_everything_and_the_updater():
    info = {"current": "1.2.3", "previous": "1.2.2", "failed": ["1.2.4"], "last_failure": "1.2.4:health", "last_success": 5}
    body = "\n".join(texts(console_ui.status_view(SESSION, status(paused=[("Ban", 300)], breaker_open=1, updater=info)).to_components()))
    for expected in ("**Database Schema:** 7", "**Circuit Breakers Open:** 1", "**Actions Paused By Limits:** Ban (5 minutes)",
                     "**Database Size:** 3.0 MB", "**Log Size:** 2 KB", "**Installed:** v1.2.3", "v1.2.4", "**Last Failure:** 1.2.4:health"):
        assert expected in body, expected
    assert "**Updates**" not in "\n".join(texts(console_ui.status_view(SESSION, status()).to_components()))


def test_time_and_size_wording():
    assert [console_ui.age(s) for s in (None, 5, 120, 3600, 7200, 90000, 200000)] == [
        "Never", "Just now", "2 minutes", "1 hour", "2 hours", "1 day", "2 days"]
    assert [console_ui.size_label(n) for n in (10, 2048, 5 * 1024 * 1024)] == ["10 bytes", "2 KB", "5.0 MB"]


def test_rules_screen_lists_every_category_with_its_count():
    payload = console_ui.rules_view(SESSION, {"offer": 3, "allow": 1}).to_components()
    select = next(c for c in components(payload) if c["type"] == 3)
    assert [o["value"] for o in select["options"]] == list(detection.CUSTOM_CATEGORIES)
    by_value = {o["value"]: o for o in select["options"]}
    assert by_value["offer"]["description"] == "3 custom phrases" and by_value["allow"]["description"] == "1 custom phrase"
    assert by_value["pricing"]["description"] == "0 custom phrases" and by_value["offer"]["label"] == CATEGORY_LABELS["offer"]
    assert select["placeholder"] == "Select a Category"


def test_phrases_cannot_forge_screen_content():
    hostile = ["## Fake Heading", "@everyone", "<@100000000000000042> hi", "[x](http://evil.example)", "**bold** `code`"]
    body = "\n".join(texts(console_ui.rule_category_view(SESSION, "offer", hostile).to_components()))
    assert not MENTION.search(body.replace("<@&", "")) and "http://" not in body
    assert not re.search(r"(?m)^## Fake", body) and body.count("## ") == 1


def test_long_phrase_lists_are_summarised_and_the_modal_prefills_them():
    phrases = [f"phrase number {i}" for i in range(60)]
    body = "\n".join(texts(console_ui.rule_category_view(SESSION, "offer", phrases).to_components()))
    assert "**Custom Phrases:** 60" in body and "And 40 more." in body and body.count("- phrase") == 20
    modal = console_ui.rule_modal(SESSION, "offer", phrases).to_dict()
    field = modal["components"][0]["component"]
    assert modal["title"] == CATEGORY_LABELS["offer"] and field["custom_id"] == "phrases" and field["required"] is False
    assert field["value"].splitlines() == phrases and field["max_length"] == 4000
    assert ids.parse_admin(modal["custom_id"]).action == "m_rule_modal"


def test_limits_screens_and_form():
    select = next(c for c in components(console_ui.limits_view(SESSION).to_components()) if c["type"] == 3)
    assert [o["value"] for o in select["options"]] == list(KIND_LABELS) and len(select["options"]) <= 25
    lines = [LimitLine("Per Server, per 10 minutes", 5, 3, 0, 12), LimitLine("All Servers, per day", 15, 15, 0, 60)]
    body = "\n".join(texts(console_ui.limit_kind_view(SESSION, "ban", lines).to_components()))
    assert "**Per Server, per 10 minutes:** 5 (Default 3)" in body and "**All Servers, per day:** 15\n" in body and "From 0 to 12" in body
    modal = console_ui.limit_modal(SESSION, "ban", lines).to_dict()
    assert [c["component"]["value"] for c in modal["components"]] == ["5", "15"] and modal["title"] == "Ban"
    assert modal["components"][0]["description"] == "From 0 to 12. Default 3."
    buttons = [c for c in components(console_ui.limit_kind_view(SESSION, "ban", lines).to_components()) if c["type"] == 2]
    assert [(b["label"], b["style"]) for b in buttons] == [("Edit", 1), ("Reset to Defaults", 2), ("Back", 2)]


def test_logs_screen_escapes_log_text_and_disables_unavailable_paging():
    page = LogPage(["2026-11-25 12:00:00,000 WARNING x ## Fake @everyone <@100000000000000042> **bold**", "2026-11-25 11:59:00,000 INFO y ok"], 0, True, False)
    payload = console_ui.logs_view(SESSION, page, "warnings").to_components()
    body = "\n".join(texts(payload))
    assert not MENTION.search(body) and not re.search(r"(?m)^## Fake", body) and "**Showing:** Warnings and Errors" in body
    quote = next(t for t in texts(payload) if t.startswith("> "))
    assert all(line.startswith("> ") for line in quote.split("\n"))
    buttons = {b["label"]: b for b in components(payload) if b["type"] == 2}
    assert buttons["Newer"]["disabled"] and not buttons["Older"]["disabled"] and buttons["Refresh"]["style"] == 1
    levels = next(c for c in components(payload) if c["type"] == 3)
    assert [o["value"] for o in levels["options"] if o.get("default")] == ["warnings"]
    empty = "\n".join(texts(console_ui.logs_view(SESSION, LogPage([], 0, False, False), "all").to_components()))
    assert "No log lines for this filter." in empty


def test_audit_screen_names_the_actor_without_pinging_anyone_else():
    from automod.console import AuditEntry
    entries = [AuditEntry(1800000000, MAINTAINER, 0, "Limits", "Ban: <@999999999999999999> @everyone ## x")]
    body = "\n".join(texts(console_ui.audit_view(SESSION, entries).to_components()))
    assert f"<@{MAINTAINER}>" in body and "<t:1800000000:R>" in body
    assert not MENTION.search(body.replace(f"<@{MAINTAINER}>", ""))
    assert "Nothing has been changed yet." in "\n".join(texts(console_ui.audit_view(SESSION, []).to_components()))


# Routing and flows.
@pytest.fixture
def bot(tmp_path):
    conn = db.connect(":memory:")
    db.migrate(conn)
    client = AutoModClient(AppSettings(token="x" * 30, data_dir=tmp_path / "data", maintainer_id=MAINTAINER), conn)
    client._connection.user = SimpleNamespace(id=510000000000009999)
    (tmp_path / "data" / "logs").mkdir(parents=True)
    return SimpleNamespace(client=client, conn=conn, tmp=tmp_path)


def dm(user_id, content="automod"):
    sent = []

    class Channel:
        id = 1

        async def send(self, **kw):
            sent.append(kw)
            return SimpleNamespace(id=len(sent), channel=SimpleNamespace(id=1))

    return SimpleNamespace(author=SimpleNamespace(id=user_id, bot=False), content=content, channel=Channel()), sent


async def open_console(bot, user=MAINTAINER):
    message, sent = dm(user)
    await bot.client._on_direct_message(message)
    return message, sent


def click(bot, session, action, *, user=MAINTAINER, values=None, kind=discord.InteractionType.component, data=None):
    payload = dict(data or {})
    if values is not None:
        payload["values"] = values
    return interaction(ids.admin_custom_id(action, session.id), user=user, guild_id=None, kind=kind, message=SimpleNamespace(edit=None), data=payload)


def maintainer_session(bot):
    return next(iter(bot.client.admin.sessions._by_id.values()))


def modal_payload(**fields):
    return {"components": [{"type": 18, "component": {"type": 4, "custom_id": k, "value": v}} for k, v in fields.items()]}


async def test_only_the_maintainer_gets_the_console(bot):
    _, sent = await open_console(bot)
    assert len(sent) == 1 and "Maintainer Console" in str(sent[0]["view"].to_components())
    other, others = dm(OWNER_USER)
    await bot.client._on_direct_message(other)
    assert others == []  # someone who owns nothing is ignored as before
    assert not any(s.maintainer for s in bot.client.admin.sessions._by_id.values() if s.owner_id == OWNER_USER)


async def test_without_a_configured_maintainer_there_is_no_console(bot):
    bot.client.admin.maintainer_id = None
    _, sent = await open_console(bot)
    assert sent == []


async def test_the_console_stays_usable_between_clicks_unlike_a_one_shot_session(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    for action in ("m_status", "m_rules", "m_home", "m_limits", "m_logs", "m_home"):
        event = click(bot, session, action)
        await bot.client.on_interaction(event)
        assert event.response.names() == ["edit_message"], action
    assert (await bot.client.admin.authorize(session.id, MAINTAINER))[0] is session  # still open after every click


async def test_nobody_else_can_use_the_console_even_with_the_session_id(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    stranger = click(bot, session, "m_limits", user=STRANGER)
    await bot.client.on_interaction(stranger)
    assert "not available" in stranger.response.calls[0][2]["content"]  # the session belongs to someone else
    # An ordinary owner session never gains console actions.
    plain = bot.client.admin.sessions.start(OWNER_USER)
    event = click(bot, plain, "m_limits", user=OWNER_USER)
    await bot.client.on_interaction(event)
    assert "not available" in event.response.calls[0][2]["content"]
    bot.client.settings = AppSettings(token="x" * 30, data_dir=bot.tmp / "data", maintainer_id=None)
    again = click(bot, session, "m_limits")
    await bot.client.on_interaction(again)
    assert "not available" in again.response.calls[0][2]["content"]  # and removing the setting removes access at once


async def test_console_actions_only_work_in_direct_messages(bot):
    await open_console(bot)
    event = click(bot, maintainer_session(bot), "m_limits")
    event.guild_id = 100000000000000001
    await bot.client.on_interaction(event)
    assert "direct messages" in event.response.calls[0][2]["content"]


async def test_editing_phrases_through_the_console_changes_detection_live(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    await bot.client.on_interaction(click(bot, session, "m_rule_class", values=["offer"]))
    edit = click(bot, session, "m_rule_edit")
    await bot.client.on_interaction(edit)
    assert edit.response.names() == ["send_modal"]
    assert edit.response.calls[0][1][0].to_dict()["title"] == CATEGORY_LABELS["offer"]
    assert evaluate(MessageContext(content="portraits for cash", **NEW)) is None
    save = click(bot, session, "m_rule_modal", kind=discord.InteractionType.modal_submit, data=modal_payload(phrases="portraits for cash\nsketches for cash"))
    await bot.client.on_interaction(save)
    assert save.response.names() == ["edit_message"] and "Saved 2 phrases" in str(save.response.calls[0][2]["view"].to_components())
    assert evaluate(MessageContext(content="portraits for cash", **NEW)) is not None  # no restart needed
    bad = click(bot, session, "m_rule_modal", kind=discord.InteractionType.modal_submit, data=modal_payload(phrases="ok phrase\nx"))
    await bot.client.on_interaction(bad)
    assert "Line 2" in str(bad.response.calls[0][2]["view"].to_components())
    assert bot.client.console.phrases("offer") == ["portraits for cash", "sketches for cash"]  # unchanged by the bad edit


async def test_phrase_actions_need_a_category_first_and_reject_made_up_ones(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    for action, kind in (("m_rule_edit", discord.InteractionType.component), ("m_rule_modal", discord.InteractionType.modal_submit)):
        event = click(bot, session, action, kind=kind, data=modal_payload(phrases="hello there"))
        await bot.client.on_interaction(event)
        assert "Select a category first" in event.response.calls[0][2]["content"]
    forged = click(bot, session, "m_rule_class", values=["not_a_category"])
    await bot.client.on_interaction(forged)
    assert "not available" in forged.response.calls[0][2]["content"]


async def test_editing_limits_through_the_console_applies_live_and_respects_ceilings(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    await bot.client.on_interaction(click(bot, session, "m_limit_kind", values=["ban"]))
    form = click(bot, session, "m_limit_edit")
    await bot.client.on_interaction(form)
    assert [c["component"]["custom_id"] for c in form.response.calls[0][1][0].to_dict()["components"]] == ["v0", "v1", "v2", "v3"]
    ok = click(bot, session, "m_limit_modal", kind=discord.InteractionType.modal_submit, data=modal_payload(v0="5", v1="10", v2="5", v3="15"))
    await bot.client.on_interaction(ok)
    assert "Saved" in str(ok.response.calls[0][2]["view"].to_components())
    assert [r.count for r in bot.client.limiter.rows("ban")] == [5, 10, 5, 15]
    too_high = click(bot, session, "m_limit_modal", kind=discord.InteractionType.modal_submit, data=modal_payload(v0="13", v1="10", v2="5", v3="15"))
    await bot.client.on_interaction(too_high)
    assert "0 to 12" in str(too_high.response.calls[0][2]["view"].to_components())
    assert bot.client.limiter.rows("ban")[0].count == 5
    reset = click(bot, session, "m_limit_reset")
    await bot.client.on_interaction(reset)
    assert [r.count for r in bot.client.limiter.rows("ban")] == [3, 10, 5, 15]


async def test_the_live_guard_the_workflow_uses_is_the_one_being_edited(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    await bot.client.on_interaction(click(bot, session, "m_limit_kind", values=["ban"]))
    await bot.client.on_interaction(click(bot, session, "m_limit_modal", kind=discord.InteractionType.modal_submit,
                                          data=modal_payload(v0="0", v1="10", v2="5", v3="15")))
    result = await bot.client.gateway.ban(100000000000000001, 5, "r")
    assert result.detail == "rate_limited"  # a limit of zero stops bans, through the same guard the workflow uses


async def test_the_flag_breaker_is_shared_with_the_running_service(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    await bot.client.on_interaction(click(bot, session, "m_limit_kind", values=["breaker"]))
    await bot.client.on_interaction(click(bot, session, "m_limit_modal", kind=discord.InteractionType.modal_submit,
                                          data=modal_payload(v0="40", v1="50", v2="60")))
    assert bot.client.service.breaker.thresholds()[0][0] == 40


async def test_limit_actions_reject_forged_choices(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    forged = click(bot, session, "m_limit_kind", values=["format_disk"])
    await bot.client.on_interaction(forged)
    assert "not available" in forged.response.calls[0][2]["content"]
    early = click(bot, session, "m_limit_edit")
    await bot.client.on_interaction(early)
    assert "Select an action first" in early.response.calls[0][2]["content"]


async def test_logs_can_be_browsed_filtered_and_downloaded(bot):
    lines = [f"2026-11-25 12:00:{i % 60:02d},000 {'ERROR' if i % 5 == 0 else 'INFO'} automod.test event {i}" for i in range(30)]
    (bot.tmp / "data" / "logs" / "automod.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    await open_console(bot)
    session = maintainer_session(bot)
    first = click(bot, session, "m_logs")
    await bot.client.on_interaction(first)
    assert "event 29" in str(first.response.calls[0][2]["view"].to_components())
    older = click(bot, session, "m_log_older")
    await bot.client.on_interaction(older)
    flat = str(older.response.calls[0][2]["view"].to_components())
    assert "event 19" in flat and "event 29" not in flat
    newer = click(bot, session, "m_log_newer")
    await bot.client.on_interaction(newer)
    assert "event 29" in str(newer.response.calls[0][2]["view"].to_components())
    await bot.client.on_interaction(click(bot, session, "m_log_newer"))  # already at the newest, stays there
    errors = click(bot, session, "m_log_level", values=["errors"])
    await bot.client.on_interaction(errors)
    flat = str(errors.response.calls[0][2]["view"].to_components())
    assert "ERROR" in flat and "INFO" not in flat
    bogus = click(bot, session, "m_log_level", values=["everything and the kitchen sink"])
    await bot.client.on_interaction(bogus)  # ignored, keeps the current filter
    assert "ERROR" in str(bogus.response.calls[0][2]["view"].to_components())
    download = click(bot, session, "m_log_file")
    await bot.client.on_interaction(download)
    sent = download.response.calls[0][2]["file"]
    assert sent.filename == "automod-log.txt" and b"event 29" in sent.fp.read()


async def test_downloading_with_no_log_says_so(bot):
    await open_console(bot)
    event = click(bot, maintainer_session(bot), "m_log_file")
    await bot.client.on_interaction(event)
    assert "no log file" in event.response.calls[0][2]["content"]


async def test_every_change_made_in_the_console_shows_in_the_audit_trail(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    await bot.client.on_interaction(click(bot, session, "m_rule_class", values=["allow"]))
    await bot.client.on_interaction(click(bot, session, "m_rule_modal", kind=discord.InteractionType.modal_submit, data=modal_payload(phrases="fine here")))
    await bot.client.on_interaction(click(bot, session, "m_limit_kind", values=["kick"]))
    await bot.client.on_interaction(click(bot, session, "m_limit_reset"))
    audit = click(bot, session, "m_audit")
    await bot.client.on_interaction(audit)
    flat = "\n".join(texts(audit.response.calls[0][2]["view"].to_components())).replace(chr(92), "")  # what Discord renders
    assert "Always Allow" in flat and "Kick: reset to defaults" in flat and f"<@{MAINTAINER}>" in flat


async def test_the_servers_button_opens_the_existing_owner_flow(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    event = click(bot, session, "m_servers")
    await bot.client.on_interaction(event)
    assert "do not own any servers" in str(event.response.calls[0][2]["view"].to_components())  # this client is in none


async def test_an_expired_console_session_stops_working(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    bot.client.admin.sessions._ttl = -1
    event = click(bot, session, "m_limits")
    await bot.client.on_interaction(event)
    assert "session has ended" in event.response.calls[0][2]["content"]


def test_every_console_action_is_a_known_admin_action_within_discords_id_limit():
    actions = [a for a in ids.ADMIN_ACTIONS if a.startswith("m_")]
    assert len(actions) == 21
    for action in actions:
        assert len(ids.admin_custom_id(action, SESSION)) <= 100
        assert ids.parse_admin(ids.admin_custom_id(action, SESSION)).action == action


def test_the_home_screen_offers_a_stop_and_then_a_resume():
    def buttons(stopped):
        payload = console_ui.home_view(SESSION, status(stopped=stopped), owns_servers=False).to_components()
        return [c for c in components(payload) if c.get("type") == 2], "\n".join(texts(payload))

    running, body = buttons(False)
    assert any(b["label"] == "Emergency Stop" and b["style"] == 4 for b in running)
    assert not any(b["label"] == "Resume" for b in running) and "STOPPED" not in body
    stopped, body = buttons(True)
    assert any(b["label"] == "Resume" for b in stopped) and not any(b["label"] == "Emergency Stop" for b in stopped)
    assert "**STOPPED.**" in body


async def test_the_emergency_stop_button_halts_the_bot_and_resume_restores_it(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    stop = click(bot, session, "m_stop")
    await bot.client.on_interaction(stop)
    shown = "\n".join(texts(stop.response.calls[0][2]["view"].to_components()))
    assert bot.client.limiter.is_paused() and bot.client.service._stopped() and "**STOPPED.**" in shown
    assert not bot.client.limiter.reserve("ban", 1).allowed and not bot.client.limiter.reserve("post", 1).allowed
    follow = click(bot, session, "m_status")  # the console itself still answers while stopped
    await bot.client.on_interaction(follow)
    assert follow.response.names() == ["edit_message"]
    resume = click(bot, session, "m_resume")
    await bot.client.on_interaction(resume)
    assert not bot.client.limiter.is_paused() and bot.client.limiter.reserve("ban", 1).allowed
    audit = bot.conn.execute("SELECT summary FROM admin_audit ORDER BY audit_id").fetchall()
    assert [r["summary"] for r in audit] == ["Stopped", "Resumed"]


async def test_nobody_but_the_maintainer_can_stop_or_resume(bot):
    await open_console(bot)
    session = maintainer_session(bot)
    for action in ("m_stop", "m_resume"):
        event = click(bot, session, action, user=STRANGER)
        await bot.client.on_interaction(event)
        assert "not available" in event.response.calls[0][2]["content"]
    assert not bot.client.limiter.is_paused()
