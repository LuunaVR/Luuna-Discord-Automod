from types import SimpleNamespace

import discord
import pytest
from fakes import Clock, FakeGateway
from test_admin import OWNER as ADMIN_OWNER  # the person who owns servers in the admin fixture
from test_admin import FakeAdminGateway  # reuse the scripted owner gateway

from automod import __main__ as entry
from automod import db, ids
from automod.admin import AdminService
from automod.bot import AutoModClient, build_intents
from automod.config import AppSettings, GuildConfig
from automod.detection import DetectionSettings
from automod.events import author_view, could_be_flagged, incoming_from_message, is_user_message
from automod.exemptions import AuthorView
from automod.models import CaseStatus
from automod.workflow import IncomingMessage, ModerationService

G1, G2 = 100000000000000001, 100000000000000002
OWNER, BOT = 500000000000000001, 500000000000000002
MODERATOR, JUNIOR, SPAMMER, RANDOM = 510000000000000001, 510000000000000002, 520000000000000001, 520000000000000002
MOD_ROLE = 600000000000000001
LOGS, GENERAL = 700000000000000001, 700000000000000003
T = 1_800_000_000
AD = "commissions are open! dm me to book your slot, special discount, prices start at $20"
CFG = GuildConfig(log_channel_id=LOGS, moderator_role_id=MOD_ROLE, detection=DetectionSettings(automatic_action="delete_and_mute"))


class Recorder:
    """Stands in for discord's interaction response and followup, recording every call."""

    def __init__(self):
        self.calls = []
        self.done = False

    def is_done(self):
        return self.done

    async def _rec(self, name, *args, **kw):
        self.calls.append((name, args, kw))
        self.done = name != "edit_message" or True

    async def send_message(self, *a, **kw): await self._rec("send_message", *a, **kw)
    async def send_modal(self, modal): await self._rec("send_modal", modal)
    async def defer(self, **kw): await self._rec("defer", **kw)
    async def edit_message(self, **kw): await self._rec("edit_message", **kw)
    async def send(self, *a, **kw): self.calls.append(("followup", a, kw))
    async def edit_original(self, **kw): self.calls.append(("edit_original_response", (), kw))

    def names(self):
        return [c[0] for c in self.calls]


def interaction(custom_id, *, user=MODERATOR, guild_id=G1, kind=discord.InteractionType.component, message=None, data=None):
    response = Recorder()
    followup = response
    payload = {"custom_id": custom_id, **(data or {})}
    return SimpleNamespace(type=kind, data=payload, response=response, followup=followup, guild_id=guild_id,
                           user=SimpleNamespace(id=user), message=message, edit_original_response=response.edit_original)


def message_obj(author=BOT, message_id=1, ephemeral=False):
    return SimpleNamespace(id=message_id, author=SimpleNamespace(id=author), flags=SimpleNamespace(ephemeral=ephemeral),
                           edit=None)


@pytest.fixture
def bot(tmp_path):
    conn = db.connect(":memory:")
    db.migrate(conn)
    settings = AppSettings(token="x" * 30, data_dir=tmp_path)
    client = AutoModClient(settings, conn)
    client._connection.user = SimpleNamespace(id=BOT)
    clock = Clock(T)
    gw = FakeGateway(OWNER, BOT)
    client.service = ModerationService(conn, gw, own_user_id=BOT, clock=clock)
    client.service.configs.save(G1, CFG, T)
    now_dt = __import__("datetime").datetime.fromtimestamp(T, tz=__import__("datetime").timezone.utc)
    client.service.activity.ensure_channels(G1, [GENERAL], now_dt)
    client.service.activity.claim_next(G1)
    client.service.activity.apply_page(G1, GENERAL, {}, None, True, now_dt)
    client.service.activity.finish_if_complete(G1, now_dt)
    gw.add_member(G1, MODERATOR, roles={MOD_ROLE}, position=10, ban_members=True, kick_members=True)
    gw.add_member(G1, JUNIOR, roles={MOD_ROLE}, position=5)
    gw.add_member(G1, SPAMMER)
    gw.add_member(G1, RANDOM, position=99, ban_members=True)
    return SimpleNamespace(client=client, gw=gw, clock=clock, svc=client.service, conn=conn)


async def flagged(bot):
    incoming = IncomingMessage(
        guild_id=G1, channel_id=GENERAL, message_id=800000000000000001, author=AuthorView(user_id=SPAMMER), content=AD,
        account_created_at=T - 86400, joined_at=T - 600,
    )
    recorded = await bot.svc.handle_message(incoming)
    return bot.svc.cases.get(G1, recorded.case.case_id)  # re-read so the review message id is present


# Construction guarantees for a shared token.
def test_intents_are_minimal(bot):
    intents = build_intents()
    for needed in ("guilds", "members", "guild_messages", "dm_messages", "message_content", "moderation"):
        assert getattr(intents, needed), needed
    for unneeded in ("presences", "voice_states", "guild_reactions", "typing", "guild_scheduled_events", "emojis_and_stickers"):
        assert not getattr(intents, unneeded), unneeded


def test_client_has_no_command_tree_and_no_presence(bot):
    assert not hasattr(bot.client, "tree") and bot.client.activity is None


# Foreign and malformed interactions.
@pytest.mark.parametrize("custom_id", [None, "", "request_to_join:5", "other-bot:v1:review:1:1", "luuna-automodx", 5])
async def test_other_bots_controls_are_never_answered(bot, custom_id):
    event = interaction(custom_id)
    await bot.client.on_interaction(event)
    assert event.response.calls == []


async def test_other_interaction_types_are_ignored(bot):
    event = interaction("luuna-automod:v1:review:1:1", kind=discord.InteractionType.application_command)
    await bot.client.on_interaction(event)
    assert event.response.calls == []


async def test_our_namespace_with_a_malformed_id_gets_a_safe_reply(bot):
    event = interaction("luuna-automod:v1:review:abc:1")
    await bot.client.on_interaction(event)
    assert event.response.names() == ["send_message"] and "not valid" in event.response.calls[0][2]["content"]


# Case interactions.
async def test_review_button_opens_the_modal_for_a_moderator(bot):
    case = await flagged(bot)
    event = interaction(ids.case_custom_id("review", G1, case.case_id), message=message_obj(message_id=case.review_message_id))
    await bot.client.on_interaction(event)
    assert event.response.names() == ["send_modal"]
    modal = event.response.calls[0][1][0].to_dict()
    assert modal["title"] == "Moderation Review"
    options = modal["components"][0]["component"]["options"]
    assert options[0]["label"] == "Ban (Recommended)" and len(options) == 6


async def test_review_button_refuses_non_moderators_even_with_powerful_permissions(bot):
    case = await flagged(bot)
    event = interaction(ids.case_custom_id("review", G1, case.case_id), user=RANDOM, message=message_obj(message_id=case.review_message_id))
    await bot.client.on_interaction(event)
    assert event.response.names() == ["send_message"] and event.response.calls[0][2]["ephemeral"] is True
    assert "permission" in event.response.calls[0][2]["content"]


async def test_junior_moderator_is_only_offered_actions_they_can_perform(bot):
    case = await flagged(bot)
    event = interaction(ids.case_custom_id("review", G1, case.case_id), user=JUNIOR, message=message_obj(message_id=case.review_message_id))
    await bot.client.on_interaction(event)
    labels = [o["label"] for o in event.response.calls[0][1][0].to_dict()["components"][0]["component"]["options"]]
    assert labels == ["Mute", "Warn", "No Action", "False Positive"]


@pytest.mark.parametrize("message", ["other_bot_message", "someone_elses", "wrong_message_id", "none"])
async def test_controls_must_come_from_our_own_review_message(bot, message):
    case = await flagged(bot)
    msg = {
        "other_bot_message": message_obj(author=999, message_id=case.review_message_id),
        "someone_elses": message_obj(author=MODERATOR, message_id=case.review_message_id),
        "wrong_message_id": message_obj(author=BOT, message_id=case.review_message_id + 1),
        "none": None,
    }[message]
    event = interaction(ids.case_custom_id("review", G1, case.case_id), message=msg)
    await bot.client.on_interaction(event)
    assert event.response.names() == ["send_message"] and "not valid" in event.response.calls[0][2]["content"]
    assert bot.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING


async def test_our_own_ephemeral_retry_message_may_reopen_the_review(bot):
    case = await flagged(bot)
    retry = message_obj(author=BOT, message_id=424242, ephemeral=True)
    event = interaction(ids.case_custom_id("review", G1, case.case_id), message=retry)
    await bot.client.on_interaction(event)
    assert event.response.names() == ["send_modal"]


async def test_cross_server_clicks_are_rejected(bot):
    case = await flagged(bot)
    event = interaction(ids.case_custom_id("review", G1, case.case_id), guild_id=G2, message=message_obj(message_id=case.review_message_id))
    await bot.client.on_interaction(event)
    assert "not available here" in event.response.calls[0][2]["content"]
    dm = interaction(ids.case_custom_id("details", G1, case.case_id), guild_id=None, message=message_obj(message_id=case.review_message_id))
    await bot.client.on_interaction(dm)
    assert "not available here" in dm.response.calls[0][2]["content"]


async def test_nonexistent_case_is_reported_without_side_effects(bot):
    event = interaction(ids.case_custom_id("review", G1, 999), message=message_obj())
    await bot.client.on_interaction(event)
    assert "could not be found" in event.response.calls[0][2]["content"]


async def test_details_are_private_complete_and_moderator_only(bot):
    case = await flagged(bot)
    event = interaction(ids.case_custom_id("details", G1, case.case_id), message=message_obj(message_id=case.review_message_id))
    await bot.client.on_interaction(event)
    assert event.response.names() == ["send_message"]
    kwargs = event.response.calls[0][2]
    assert kwargs["ephemeral"] is True and kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    flat = str(kwargs["view"].to_components())
    assert "Moderation Details" in flat and "book your slot" in flat
    denied = interaction(ids.case_custom_id("details", G1, case.case_id), user=RANDOM, message=message_obj(message_id=case.review_message_id))
    await bot.client.on_interaction(denied)
    assert "permission" in denied.response.calls[0][2]["content"] and "view" not in denied.response.calls[0][2]


def modal_event(case, user, action, reason=None, guild_id=G1):
    comps = [{"type": 18, "component": {"type": 3, "custom_id": "action", "values": [action] if action else []}}]
    if reason is not None:
        comps.append({"type": 18, "component": {"type": 4, "custom_id": "reason", "value": reason}})
    return interaction(ids.case_custom_id("review_modal", G1, case.case_id), user=user, guild_id=guild_id,
                       kind=discord.InteractionType.modal_submit, data={"components": comps})


async def test_review_submission_resolves_the_case_and_answers_privately(bot):
    case = await flagged(bot)
    event = modal_event(case, MODERATOR, "BAN")
    await bot.client.on_interaction(event)
    assert event.response.names()[0] == "defer" and event.response.calls[0][2]["ephemeral"] is True
    assert "Resolved as BAN" in event.response.calls[-1][2]["content"] and event.response.calls[-1][2]["ephemeral"] is True
    assert bot.gw.names("ban") == ["ban"]
    assert bot.svc.cases.get(G1, case.case_id).status is CaseStatus.RESOLVED


async def test_failed_validation_does_nothing_and_offers_to_reopen_the_review(bot):
    case = await flagged(bot)
    event = modal_event(case, MODERATOR, "WARN", reason="  ")
    await bot.client.on_interaction(event)
    answer = event.response.calls[-1][2]
    assert answer["ephemeral"] is True and "view" in answer
    assert "Provide a reason" in str(answer["view"].to_components())
    buttons = [c for row in answer["view"].to_components() if row["type"] == 1 for c in row["components"]]
    assert [b["label"] for b in buttons] == ["Review"] and ids.parse_case(buttons[0]["custom_id"]).action == "review"
    assert not bot.gw.names("ban", "kick", "send_dm") and bot.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING


async def test_unauthorized_submission_is_refused(bot):
    case = await flagged(bot)
    event = modal_event(case, RANDOM, "BAN")
    await bot.client.on_interaction(event)
    assert "permission" in event.response.calls[-1][2]["content"] and not bot.gw.names("ban")


async def test_tampered_modal_values_are_refused(bot):
    case = await flagged(bot)
    for action in ("HACK", "", None, "ban"):
        event = modal_event(case, MODERATOR, action)
        await bot.client.on_interaction(event)
        assert not bot.gw.names("ban", "kick")
    assert bot.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING


# Administration through direct messages.
@pytest.fixture
def admin(bot):
    gw = FakeAdminGateway()
    bot.client.admin = AdminService(bot.conn, gw, clock=bot.clock)
    return SimpleNamespace(gw=gw, svc=bot.client.admin)


async def start_session(admin, user=ADMIN_OWNER, guild=None):
    result = await admin.svc.handle_dm(user, "automod")
    session = result.session
    if guild:
        await admin.svc.choose_server(session, str(guild))
    return session


def admin_click(session, action, *, user=ADMIN_OWNER, values=None, kind=discord.InteractionType.component, data=None):
    payload = dict(data or {})
    if values is not None:
        payload["values"] = values
    return interaction(ids.admin_custom_id(action, session.id), user=user, guild_id=None, kind=kind,
                       message=SimpleNamespace(edit=_noop), data=payload)


async def _noop(**kw):
    return None


async def test_admin_controls_are_dm_only_and_owner_only(bot, admin):
    session = await start_session(admin, guild=100000000000000001)
    in_guild = admin_click(session, "recheck")
    in_guild.guild_id = G1
    await bot.client.on_interaction(in_guild)
    assert "direct messages" in in_guild.response.calls[0][2]["content"]
    stranger = admin_click(session, "recheck", user=510000000000000002)
    await bot.client.on_interaction(stranger)
    assert "not available" in stranger.response.calls[0][2]["content"]
    assert admin.svc.health.get(100000000000000001) is None  # nothing happened


async def test_server_selection_shows_the_panel(bot, admin):
    session = await start_session(admin)
    event = admin_click(session, "server_select", values=["100000000000000001"])
    await bot.client.on_interaction(event)
    assert event.response.names() == ["edit_message"]
    assert "Automated Moderation" in str(event.response.calls[0][2]["view"].to_components())
    forged = admin_click(session, "server_select", values=["100000000000000003"])  # a server they do not own
    await bot.client.on_interaction(forged)
    assert "not available" in forged.response.calls[0][2]["content"]


async def test_recheck_shows_its_result_in_the_same_message_and_the_session_carries_on(bot, admin):
    session = await start_session(admin, guild=100000000000000001)
    event = admin_click(session, "recheck")
    await bot.client.on_interaction(event)
    assert event.response.names() == ["edit_message"]  # the same message, not a new one
    result = event.response.calls[0][2]["view"].to_components()
    assert [b["label"] for b in result[-1]["components"]] == ["Back"]
    back = admin_click(session, "back_panel")
    await bot.client.on_interaction(back)
    assert back.response.names() == ["edit_message"] and "Automated Moderation" in str(back.response.calls[0][2]["view"].to_components())
    again = admin_click(session, "recheck")
    await bot.client.on_interaction(again)
    assert again.response.names() == ["edit_message"]  # nothing ended, so there is no need to type automod again


async def pick(bot, session, short, values):
    opened = admin_click(session, f"pick_{short}")
    await bot.client.on_interaction(opened)
    assert opened.response.names() == ["edit_message"]
    event = admin_click(session, f"cfg_{short}", values=values)
    await bot.client.on_interaction(event)
    assert event.response.names() == ["edit_message"]  # the picker redraws in the same message
    done = admin_click(session, "pick_back")
    await bot.client.on_interaction(done)
    return done


async def test_configuration_flow_stages_choices_then_saves_once(bot, admin):
    session = await start_session(admin, guild=100000000000000001)
    await bot.client.on_interaction(admin_click(session, "configure"))
    await pick(bot, session, "logs", ["700000000000000001"])
    await pick(bot, session, "mod", ["600000000000000001"])
    shown = await pick(bot, session, "exempt_roles", ["600000000000000003"])
    assert "unsaved changes" in str(shown.response.calls[0][2]["view"].to_components())
    assert admin.svc.current_config(100000000000000001).exempt_role_ids == frozenset()  # nothing is saved yet
    save = admin_click(session, "save")
    await bot.client.on_interaction(save)
    cfg = admin.svc.current_config(100000000000000001)
    assert (cfg.log_channel_id, cfg.moderator_role_id) == (700000000000000001, 600000000000000001)
    assert cfg.exempt_role_ids == {600000000000000003}
    assert save.response.names() == ["edit_message"] and not session.pending
    result = save.response.calls[0][2]["view"].to_components()
    assert "Configuration Saved" in str(result) and [b["label"] for b in result[-1]["components"]] == ["Back"]
    again = admin_click(session, "configure")
    await bot.client.on_interaction(again)
    assert again.response.names() == ["edit_message"]  # still the same session


async def test_a_choice_the_menu_did_not_offer_is_ignored(bot, admin):
    session = await start_session(admin, guild=100000000000000001)
    await bot.client.on_interaction(admin_click(session, "pick_logs"))
    await bot.client.on_interaction(admin_click(session, "cfg_logs", values=["799999999999999999"]))  # another server's channel
    assert "log_channel_id" in session.pending and session.pending["log_channel_id"] is None
    stray = admin_click(session, "cfg_mod", values=["600000000000000001"])  # a menu that is not open
    await bot.client.on_interaction(stray)
    assert "Open that setting first" in stray.response.calls[0][2]["content"] and "moderator_role_id" not in session.pending
    assert admin.svc.configs.get(100000000000000001) == CFG  # nothing was saved


async def test_trusted_users_are_entered_by_id_in_a_form(bot, admin):
    session = await start_session(admin, guild=100000000000000001)
    form = admin_click(session, "trusted_modal", kind=discord.InteractionType.modal_submit,
                       data={"components": [{"type": 18, "component": {"type": 4, "custom_id": "users", "value": "510000000000000001 <@510000000000000002>"}}]})
    await bot.client.on_interaction(form)
    assert form.response.names() == ["edit_message"] and session.pending["trusted_user_ids"] == [510000000000000001, 510000000000000002]
    bad = admin_click(session, "trusted_modal", kind=discord.InteractionType.modal_submit,
                      data={"components": [{"type": 18, "component": {"type": 4, "custom_id": "users", "value": "not-an-id"}}]})
    await bot.client.on_interaction(bad)
    assert "not a user ID" in bad.response.calls[0][2]["content"]
    assert session.pending["trusted_user_ids"] == [510000000000000001, 510000000000000002]  # the earlier entry is kept


async def test_asking_again_reuses_the_menu_message_that_is_already_there(bot, admin):
    edits, sent = [], []

    class Partial:
        def __init__(self, message_id):
            self.id = message_id

        async def edit(self, **kw):
            edits.append((self.id, kw))
            return SimpleNamespace(id=self.id, channel=SimpleNamespace(id=1))

    class Channel:
        id = 1

        def get_partial_message(self, message_id):
            return Partial(message_id)

        async def send(self, **kw):
            sent.append(kw)
            return SimpleNamespace(id=900 + len(sent), channel=SimpleNamespace(id=1))

    message = SimpleNamespace(author=SimpleNamespace(id=ADMIN_OWNER, bot=False), content="automod", channel=Channel())
    await bot.client._on_direct_message(message)
    assert len(sent) == 1 and not edits
    await bot.client._on_direct_message(message)
    assert len(sent) == 1 and [e[0] for e in edits] == [901]  # edited in place, nothing new was sent
    new_session = next(iter(bot.client.admin.sessions._by_id.values()))
    assert new_session.message_id == 901


async def test_detection_modal_stages_validated_settings(bot, admin):
    session = await start_session(admin, guild=100000000000000001)
    fields = {"established": "40", "kick_days": "45", "account_days": "30", "auto_action": "delete and mute", "reminders": "2, 12"}
    comps = [{"type": 18, "component": {"type": 4, "custom_id": k, "value": v}} for k, v in fields.items()]
    event = admin_click(session, "detection_modal", kind=discord.InteractionType.modal_submit, data={"components": comps})
    await bot.client.on_interaction(event)
    assert session.pending["detection"]["established_message_count"] == 40 and session.pending["reminder_offsets"] == [7200, 43200]
    bad = admin_click(session, "detection_modal", kind=discord.InteractionType.modal_submit,
                      data={"components": [{"type": 18, "component": {"type": 4, "custom_id": "established", "value": "zero"}}]})
    await bot.client.on_interaction(bad)
    assert "must be" in bad.response.calls[0][2]["content"]


async def test_test_modal_simulates_without_side_effects(bot, admin):
    session = await start_session(admin, guild=100000000000000001)
    fields = {"message": AD, "account_age": "2", "days_joined": "0", "previous": "0"}
    comps = [{"type": 18, "component": {"type": 4, "custom_id": k, "value": v}} for k, v in fields.items()]
    event = admin_click(session, "test_modal", kind=discord.InteractionType.modal_submit, data={"components": comps})
    await bot.client.on_interaction(event)
    flat = str(event.response.calls[0][2]["view"].to_components())
    assert "Detection Test Result" in flat and "DELETE & MUTE" in flat and "No Actions Performed" in flat
    assert bot.conn.execute("SELECT COUNT(*) AS n FROM cases").fetchone()["n"] == 0
    assert not bot.gw.calls


# Message conversion.
def fake_message(**kw):
    author = kw.pop("author", SimpleNamespace(id=SPAMMER, bot=False, system=False, created_at=__import__("datetime").datetime.fromtimestamp(T - 86400, tz=__import__("datetime").timezone.utc)))
    base = dict(guild=SimpleNamespace(id=G1), channel=SimpleNamespace(id=GENERAL, parent_id=None), id=7, author=author,
                content=AD, attachments=[], webhook_id=None, type=discord.MessageType.default)
    base.update(kw)
    return SimpleNamespace(**base)


def test_user_messages_are_recognised():
    assert is_user_message(fake_message())
    assert is_user_message(fake_message(type=discord.MessageType.reply))
    assert not is_user_message(fake_message(webhook_id=5))
    assert not is_user_message(fake_message(type=discord.MessageType.new_member))
    assert not is_user_message(fake_message(author=SimpleNamespace(id=1, bot=True, system=False)))
    assert not is_user_message(fake_message(author=SimpleNamespace(id=1, bot=False, system=True)))


def test_prefilter_skips_ordinary_chat_and_keeps_anything_flaggable():
    assert not could_be_flagged("") and not could_be_flagged("what game is this?") and not could_be_flagged("art is cool")
    assert could_be_flagged(AD) and could_be_flagged("commissions are open") and could_be_flagged("check out my new art, link in my bio")


def test_incoming_message_carries_only_what_the_workflow_needs():
    msg = fake_message(attachments=[SimpleNamespace(filename="a.png", size=5, content_type="image/png", url="https://cdn/x?sig=SECRET")])
    incoming = incoming_from_message(msg)
    assert incoming.guild_id == G1 and incoming.channel_id == GENERAL and incoming.author.user_id == SPAMMER
    assert incoming.account_created_at == T - 86400 and incoming.joined_at is None
    assert incoming.attachments == ({"name": "a.png", "size": 5, "content_type": "image/png"},)
    assert "SECRET" not in str(incoming)
    assert incoming_from_message(fake_message(guild=None)) is None
    assert incoming_from_message(fake_message(webhook_id=3)) is None


def test_thread_messages_carry_their_parent_channel():
    msg = fake_message(channel=SimpleNamespace(id=GENERAL + 5, parent_id=GENERAL))
    assert incoming_from_message(msg).parent_channel_id == GENERAL


def test_author_roles_exclude_everyone():
    role = lambda i, default=False: SimpleNamespace(id=i, is_default=lambda: default)  # noqa: E731
    member = SimpleNamespace(id=1, bot=False, system=False, roles=[role(5, True), role(6)])
    assert author_view(member).role_ids == {6}


# Entry point.
def test_check_mode_validates_without_connecting(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AUTOMOD_DISCORD_TOKEN", "x" * 30)
    monkeypatch.setenv("AUTOMOD_DATA_DIR", str(tmp_path / "data"))
    assert entry.main(["--check"]) == 0
    assert capsys.readouterr().out.startswith("ok version=")
    assert (tmp_path / "data" / "automod.db").exists()


def test_missing_configuration_is_reported_without_a_traceback(monkeypatch, capsys):
    monkeypatch.delenv("AUTOMOD_DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("AUTOMOD_ENV_FILE", raising=False)
    assert entry.main(["--check"]) == 2
    assert "configuration error" in capsys.readouterr().err


def test_env_file_is_used_but_real_environment_wins(monkeypatch, tmp_path):
    env_file = tmp_path / "env"
    env_file.write_text("AUTOMOD_DISCORD_TOKEN=" + "f" * 30 + "\nAUTOMOD_LOG_LEVEL=DEBUG\n", encoding="utf-8")
    monkeypatch.setenv("AUTOMOD_ENV_FILE", str(env_file))
    monkeypatch.setenv("AUTOMOD_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.delenv("AUTOMOD_DISCORD_TOKEN", raising=False)
    assert entry.main(["--check"]) == 0
    monkeypatch.setenv("AUTOMOD_LOG_LEVEL", "NOPE")
    assert entry.main(["--check"]) == 2  # the environment overrides the file, and the bad value is caught


def test_version_flag(capsys):
    assert entry.main(["--version"]) == 0 and capsys.readouterr().out.strip()


async def test_sending_a_tested_message_to_moderators_posts_a_review(bot, admin):
    session = await start_session(admin, guild=100000000000000001)
    form = {"message": "my commissions are open, dm me", "user_id": "530000000000000099"}
    comps = [{"type": 18, "component": {"type": 4, "custom_id": k, "value": v}} for k, v in form.items()]
    result = admin_click(session, "test_modal", kind=discord.InteractionType.modal_submit, data={"components": comps})
    await bot.client.on_interaction(result)
    view = result.response.calls[0][2]["view"].to_components()
    labels = [b["label"] for row in view[1:] for b in row["components"]]
    assert labels == ["Send to Moderators", "Test Again", "Back"] and session.test_case is not None
    send = admin_click(session, "test_send")
    await bot.client.on_interaction(send)
    assert send.response.names() == ["edit_message"] and "Sent to the moderation logs channel" in str(send.response.calls[0][2]["view"].to_components())
    assert bot.gw.reviews and bot.svc.cases.open_case_for_user(100000000000000001, 530000000000000099).is_test
    assert session.test_case is None
    again = admin_click(session, "test_send")  # sending twice needs a new test
    await bot.client.on_interaction(again)
    assert "Run a test" in again.response.calls[0][2]["content"]


async def test_rescan_shows_progress_then_the_result_in_the_same_message(bot, admin):
    session = await start_session(admin, guild=100000000000000001)
    event = admin_click(session, "rescan")
    await bot.client.on_interaction(event)
    assert event.response.names() == ["edit_message", "edit_original_response"]
    progress, result = (c[2]["view"].to_components() for c in event.response.calls)
    assert "Reading the last 24 hours" in str(progress) and not any(c["type"] == 1 for c in progress)  # nothing to click meanwhile
    assert "Rescan Of The Last 24 Hours" in str(result) and "Nothing new to report." in str(result)
    assert [b["label"] for b in result[-1]["components"]] == ["Rescan Again", "Back"]
    assert not bot.svc.cases.list_open(100000000000000001) and not bot.gw.reviews
    again = admin_click(session, "rescan")  # a second press right away is refused kindly, not run
    await bot.client.on_interaction(again)
    assert "just finished" in str(again.response.calls[1][2]["view"].to_components())


async def test_only_the_owner_can_rescan_and_a_failure_is_reported_not_raised(bot, admin):
    session = await start_session(admin, guild=100000000000000001)
    stranger = admin_click(session, "rescan", user=510000000000000002)
    await bot.client.on_interaction(stranger)
    assert "not available" in stranger.response.calls[0][2]["content"]

    async def broken(*args, **kwargs):
        raise RuntimeError("boom")

    bot.client.service.rescan_recent = broken
    event = admin_click(session, "rescan")
    await bot.client.on_interaction(event)
    assert "could not finish" in str(event.response.calls[1][2]["view"].to_components())


async def test_the_showcase_switch_is_staged_then_saved_like_any_other_setting(bot, admin):
    session = await start_session(admin, guild=100000000000000001)
    assert admin.svc.current_config(100000000000000001).showcase_live is False
    on = admin_click(session, "toggle_live")
    await bot.client.on_interaction(on)
    assert on.response.names() == ["edit_message"] and session.pending["showcase_live"] is True
    assert "On. New posts are reported as they happen." in str(on.response.calls[0][2]["view"].to_components())
    assert admin.svc.current_config(100000000000000001).showcase_live is False  # nothing is saved until Save
    off = admin_click(session, "toggle_live")
    await bot.client.on_interaction(off)
    assert session.pending["showcase_live"] is False
    await bot.client.on_interaction(admin_click(session, "toggle_live"))
    await bot.client.on_interaction(admin_click(session, "save"))
    assert admin.svc.current_config(100000000000000001).showcase_live is True


async def test_every_channel_can_be_reached_and_chosen_by_paging_through_the_menu(bot, admin):
    from test_admin import ROLES
    from automod.admin import GuildStructure

    rows = tuple((700000000000001000 + n, f"channel-{n}", "Chat") for n in range(60))
    structure = GuildStructure(ROLES, frozenset(i for i, _, _ in rows), roles=(), channels=rows)

    async def lots(guild_id):
        return structure

    admin.gw.guild_structure = lots
    session = await start_session(admin, guild=100000000000000001)

    def offered(event):
        view = event.response.calls[0][2]["view"].to_components()
        select = next(c for r in view if r["type"] == 1 for c in r["components"] if c["type"] == 3)
        return [int(o["value"]) for o in select["options"]]

    seen, last = [], None
    first = admin_click(session, "pick_showcase")
    await bot.client.on_interaction(first)
    seen += offered(first)
    for _ in range(2):
        nxt = admin_click(session, "pick_next")
        await bot.client.on_interaction(nxt)
        assert nxt.response.names() == ["edit_message"]
        last = offered(nxt)
        seen += last
    assert sorted(seen) == [i for i, _, _ in rows]  # 25, 25 and 10, with nothing missing and nothing repeated
    chosen = admin_click(session, "cfg_showcase", values=[str(last[3])])  # a channel that is only on the third page
    await bot.client.on_interaction(chosen)
    assert chosen.response.names() == ["edit_message"] and session.pending["showcase_channel_ids"] == [last[3]]
    back = admin_click(session, "pick_prev")
    await bot.client.on_interaction(back)
    earlier = offered(back)
    again = admin_click(session, "cfg_showcase", values=[str(earlier[0])])  # a second choice on another page keeps the first
    await bot.client.on_interaction(again)
    assert session.pending["showcase_channel_ids"] == sorted([earlier[0], last[3]])


async def test_show_all_channels_opens_the_full_list_and_keeps_what_was_already_chosen(bot, admin):
    from test_admin import ROLES
    from automod.admin import GuildStructure

    rows = ((700000000000002001, "art-share", "Community"), (700000000000002002, "pics", "Community"),
            (700000000000002003, "general", "Chat"), (700000000000002004, "memes", "Chat"))
    structure = GuildStructure(ROLES, frozenset(i for i, _, _ in rows), roles=(), channels=rows)

    async def named(guild_id):
        return structure

    admin.gw.guild_structure = named
    session = await start_session(admin, guild=100000000000000001)

    def options(event):
        view = event.response.calls[0][2]["view"].to_components()
        return [o["value"] for r in view if r["type"] == 1 for c in r["components"] if c["type"] == 3 for o in c["options"]]

    opened = admin_click(session, "pick_showcase")
    await bot.client.on_interaction(opened)
    assert options(opened) == ["700000000000002001", "700000000000002002", "all"]
    more = admin_click(session, "cfg_showcase", values=["700000000000002002", "all"])  # one choice and Show All together
    await bot.client.on_interaction(more)
    assert options(more) == [str(i) for i, _, _ in rows] and session.pending["showcase_channel_ids"] == [700000000000002002]
    other = admin_click(session, "cfg_showcase", values=["700000000000002002", "700000000000002004"])  # a channel with an unrelated name
    await bot.client.on_interaction(other)
    assert session.pending["showcase_channel_ids"] == [700000000000002002, 700000000000002004]
    back = admin_click(session, "pick_suggested")
    await bot.client.on_interaction(back)
    assert options(back) == ["700000000000002001", "700000000000002002", "all"]
    assert session.pending["showcase_channel_ids"] == [700000000000002002, 700000000000002004]  # still chosen, though not listed now
    forged = admin_click(session, "cfg_showcase", values=["700000000000002003"])  # not on the page being shown
    await bot.client.on_interaction(forged)
    assert 700000000000002003 not in session.pending["showcase_channel_ids"]
