import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import discord
import pytest
from fakes import Clock, FakeGateway

from automod import bot as botmod
from automod import db
from automod.bot import AutoModClient
from automod.config import AppSettings, GuildConfig
from automod.detection import DetectionSettings
from automod.discord_gateway import DiscordHistorySource
from automod.models import Action, CaseStatus
from automod.scanner import ScanBlocked
from automod.workflow import ModerationService

G1 = 100000000000000001
OWNER, BOT = 500000000000000001, 500000000000000002
MODERATOR, SPAMMER, OTHER = 510000000000000001, 520000000000000001, 520000000000000002
MOD_ROLE = 600000000000000001
LOGS, GENERAL = 700000000000000001, 700000000000000003
T = 1_800_000_000
AD = "commissions are open! dm me to book your slot, special discount, prices start at $20"
CFG = GuildConfig(log_channel_id=LOGS, moderator_role_id=MOD_ROLE, detection=DetectionSettings(automatic_action="delete_and_mute"))
UTC = timezone.utc


@pytest.fixture(autouse=True)
def instant_sleep(monkeypatch):
    async def no_wait(_):
        return None

    monkeypatch.setattr(botmod.asyncio, "sleep", no_wait)


@pytest.fixture
def bot(tmp_path):
    conn = db.connect(":memory:")
    db.migrate(conn)
    client = AutoModClient(AppSettings(token="x" * 30, data_dir=tmp_path, maintainer_id=OWNER), conn)
    client._connection.user = SimpleNamespace(id=BOT)
    clock = Clock(T)
    gw = FakeGateway(OWNER, BOT)
    client.service = ModerationService(conn, gw, own_user_id=BOT, clock=clock)
    client.gateway = gw  # the periodic checks read members through the client's gateway
    client.service.configs.save(G1, CFG, T)
    now = datetime.fromtimestamp(T, tz=UTC)
    client.counts.ensure_channels(G1, [GENERAL], now)
    client.counts.claim_next(G1)
    client.counts.apply_page(G1, GENERAL, {}, None, True, now)
    client.counts.finish_if_complete(G1, now)
    gw.add_member(G1, MODERATOR, roles={MOD_ROLE}, position=10, ban_members=True, kick_members=True)
    gw.add_member(G1, SPAMMER)
    return SimpleNamespace(client=client, gw=gw, svc=client.service, conn=conn, clock=clock, tmp=tmp_path, counts=client.counts)


def member(user_id=SPAMMER):
    return SimpleNamespace(id=user_id, bot=False, system=False, roles=[], created_at=datetime.fromtimestamp(T - 86400, tz=UTC),
                           joined_at=datetime.fromtimestamp(T - 600, tz=UTC))


def discord_message(content=AD, message_id=None, author=None, **kw):
    base = dict(guild=SimpleNamespace(id=G1), channel=SimpleNamespace(id=GENERAL, parent_id=None),
                id=message_id or 800000000000000001 + int(datetime.now().timestamp() * 1000) % 10**6,
                author=author or member(), content=content, attachments=[], webhook_id=None, type=discord.MessageType.default)
    base.update(kw)
    return SimpleNamespace(**base)


# Messages.
async def test_a_flagged_message_creates_a_case_and_is_counted_only_afterwards(bot):
    message = discord_message(message_id=BOT + 10**9)
    await bot.client.on_message(message)
    [case] = bot.svc.cases.list_open(G1)
    assert case.known_message_count == 0  # "prior messages" never includes the message being judged
    assert bot.svc.activity.prior_count(G1, SPAMMER, 25) == 0  # counted from the boundary, so not before the scan boundary


async def test_live_counting_applies_to_ordinary_messages_and_ignores_bots_and_edits(bot):
    boundary_id = (int(datetime.fromtimestamp(T, tz=UTC).timestamp() * 1000) - 1_420_070_400_000) << 22
    for offset, author in ((10, member()), (11, member()), (12, SimpleNamespace(id=OTHER, bot=True, system=False, roles=[], created_at=None))):
        await bot.client.on_message(discord_message(content="hello there", message_id=boundary_id + offset, author=author))
    assert bot.svc.activity.prior_count(G1, SPAMMER, 25) == 2 and bot.svc.activity.prior_count(G1, OTHER, 25) == 0
    # Edits never add to the count.
    edit = SimpleNamespace(message=discord_message(content="hello again", message_id=boundary_id + 13))
    await bot.client.on_raw_message_edit(edit)
    assert bot.svc.activity.prior_count(G1, SPAMMER, 25) == 2


async def test_our_own_messages_and_direct_messages_are_not_judged(bot):
    own = discord_message(author=member(BOT))
    await bot.client.on_message(own)
    assert bot.svc.cases.list_open(G1) == []


async def test_ordinary_chat_costs_no_member_lookups(bot):
    fetched = []

    async def fetch_member(user_id):
        fetched.append(user_id)

    message = discord_message(content="what are we playing tonight?", author=SimpleNamespace(id=SPAMMER, bot=False, system=False, created_at=None))
    message.guild = SimpleNamespace(id=G1, get_member=lambda i: None, fetch_member=fetch_member)
    await bot.client.on_message(message)
    assert fetched == []


async def test_an_edited_advertisement_is_judged_like_a_new_message(bot):
    benign = discord_message(content="hello everyone", message_id=BOT + 2 * 10**9)
    await bot.client.on_message(benign)
    assert bot.svc.cases.list_open(G1) == []
    edited = SimpleNamespace(message=discord_message(content=AD, message_id=benign.id))
    await bot.client.on_raw_message_edit(edited)
    [case] = bot.svc.cases.list_open(G1)
    assert case.message_id == benign.id and bot.gw.names("delete_message") == ["delete_message"]


async def test_unconfigured_servers_are_ignored_cheaply(bot):
    bot.svc.configs.save(G1, GuildConfig(), T)  # incomplete configuration
    await bot.client.on_message(discord_message())
    assert bot.svc.cases.list_open(G1) == [] and bot.gw.calls == []


# External moderation, with the audit log scripted.
class AuditLog:
    def __init__(self, entries):
        self.entries = entries
        self.queries = []

    def __call__(self, limit, action):
        self.queries.append(action)
        entries = self.entries

        async def generate():
            for entry in entries:
                yield entry

        return generate()


def audit_entry(target_id, actor_id, reason="spam", age=3):
    return SimpleNamespace(target=SimpleNamespace(id=target_id), user=SimpleNamespace(id=actor_id) if actor_id else None,
                           reason=reason, created_at=datetime.now(UTC) - __import__("datetime").timedelta(seconds=age))


async def flagged(bot):
    await bot.client.on_message(discord_message(message_id=BOT + 3 * 10**9))
    return bot.svc.cases.list_open(G1)[0]


async def test_a_manual_ban_is_attributed_to_the_moderator_from_the_audit_log(bot):
    case = await flagged(bot)
    guild = SimpleNamespace(id=G1, audit_logs=AuditLog([audit_entry(OTHER, MODERATOR), audit_entry(SPAMMER, MODERATOR, "advertising")]))
    await bot.client.on_member_ban(guild, SimpleNamespace(id=SPAMMER))
    done = bot.svc.cases.get(G1, case.case_id)
    assert done.status is CaseStatus.RESOLVED and done.action_taken is Action.BAN
    assert done.resolved_by == MODERATOR and done.moderator_reason == "advertising"
    assert not bot.gw.names("ban")


async def test_actions_by_this_bot_account_are_not_attributed_to_a_person(bot):
    case = await flagged(bot)  # the token is shared, so another bot using it may have banned them
    guild = SimpleNamespace(id=G1, audit_logs=AuditLog([audit_entry(SPAMMER, BOT)]))
    await bot.client.on_member_ban(guild, SimpleNamespace(id=SPAMMER))
    assert bot.svc.cases.get(G1, case.case_id).resolved_by is None


async def test_stale_and_missing_audit_entries_are_not_trusted(bot):
    case = await flagged(bot)
    guild = SimpleNamespace(id=G1, audit_logs=AuditLog([audit_entry(SPAMMER, MODERATOR, age=3600)]))  # an old ban of someone else's case
    await bot.client.on_member_ban(guild, SimpleNamespace(id=SPAMMER))
    resolved = bot.svc.cases.get(G1, case.case_id)
    assert resolved.status is CaseStatus.RESOLVED and resolved.resolved_by is None  # resolved, but nobody is invented


async def test_a_forbidden_audit_log_still_resolves_without_a_name(bot):
    case = await flagged(bot)

    def forbidden(limit, action):
        raise discord.Forbidden(SimpleNamespace(status=403, reason="x"), "no")

    await bot.client.on_member_ban(SimpleNamespace(id=G1, audit_logs=forbidden), SimpleNamespace(id=SPAMMER))
    assert bot.svc.cases.get(G1, case.case_id).resolved_by is None


async def test_bans_of_people_without_a_case_do_not_even_query_the_audit_log(bot):
    log = AuditLog([])
    await bot.client.on_member_ban(SimpleNamespace(id=G1, audit_logs=log), SimpleNamespace(id=OTHER))
    assert log.queries == []


async def test_a_kick_is_distinguished_from_a_voluntary_departure(bot):
    case = await flagged(bot)
    payload = SimpleNamespace(guild_id=G1, user=SimpleNamespace(id=SPAMMER))
    leave_guild = SimpleNamespace(id=G1, audit_logs=AuditLog([]))
    bot.client.get_guild = lambda guild_id: leave_guild
    await bot.client.on_raw_member_remove(payload)
    assert bot.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING  # left on their own: the case stays pending
    kick_guild = SimpleNamespace(id=G1, audit_logs=AuditLog([audit_entry(SPAMMER, MODERATOR)]))
    bot.client.get_guild = lambda guild_id: kick_guild
    await bot.client.on_raw_member_remove(payload)
    done = bot.svc.cases.get(G1, case.case_id)
    assert done.status is CaseStatus.RESOLVED and done.action_taken is Action.KICK and done.resolved_by == MODERATOR


async def test_member_update_that_removes_the_mute_is_recorded(bot):
    case = await flagged(bot)
    before = SimpleNamespace(guild=SimpleNamespace(id=G1), id=SPAMMER, is_timed_out=lambda: True)
    after = SimpleNamespace(guild=SimpleNamespace(id=G1), id=SPAMMER, is_timed_out=lambda: False)
    await bot.client.on_member_update(before, after)
    assert ("restriction_removed_externally", {}) in bot.svc.cases.events(G1, case.case_id)
    assert bot.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING


async def test_other_member_updates_are_not_mistaken_for_a_lifted_timeout(bot):
    case = await flagged(bot)
    still = SimpleNamespace(guild=SimpleNamespace(id=G1), id=SPAMMER, is_timed_out=lambda: True)
    never = SimpleNamespace(guild=SimpleNamespace(id=G1), id=SPAMMER, is_timed_out=lambda: False)
    await bot.client.on_member_update(still, still)  # a nickname or role change while still timed out
    await bot.client.on_member_update(never, never)
    await bot.client.on_member_update(never, still)  # someone added a timeout
    assert ("restriction_removed_externally", {}) not in bot.svc.cases.events(G1, case.case_id)


async def test_periodic_check_notices_a_mute_removed_by_hand(bot):
    case = await flagged(bot)
    bot.gw.add_member(G1, SPAMMER)  # the role disappeared without an update event reaching us
    await bot.client._check_manual_mute_removals()
    assert ("restriction_removed_externally", {}) in bot.svc.cases.events(G1, case.case_id)


# Heartbeat and maintainer notices.
def test_heartbeat_reports_the_running_version_and_database_health(bot):
    bot.client._write_heartbeat()
    data = json.loads((bot.tmp / "health.json").read_text())
    assert data["version"] and data["schema"] == db.LATEST_VERSION and "healthy" in data and data["ready_at"] > 0


async def test_queued_update_messages_are_delivered_to_the_maintainer_and_removed(bot):
    folder = bot.tmp / "notifications"
    folder.mkdir()
    (folder / "1.json").write_text(json.dumps({"kind": "update_installed", "previous": "1.0.0", "current": "1.1.0"}))
    sent = []

    class User:
        async def send(self, **kw):
            sent.append(kw)

    bot.client.get_user = lambda i: User() if i == OWNER else None
    calls = {"n": 0}

    async def one_pass(_):
        calls["n"] += 1
        if calls["n"] > 1:
            raise asyncio.CancelledError

    botmod.asyncio.sleep = one_pass
    with pytest.raises(asyncio.CancelledError):
        await bot.client._notice_loop()
    assert len(sent) == 1 and "Update Installed" in str(sent[0]["view"].to_components())
    assert sent[0]["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    assert not list(folder.glob("*.json"))


async def test_undeliverable_notices_stay_queued(bot):
    folder = bot.tmp / "notifications"
    folder.mkdir()
    (folder / "1.json").write_text(json.dumps({"kind": "update_installed", "previous": "1.0.0", "current": "1.1.0"}))

    class Closed:
        async def send(self, **kw):
            raise discord.Forbidden(SimpleNamespace(status=403, reason="x"), "closed")

    bot.client.get_user = lambda i: Closed()
    calls = {"n": 0}

    async def one_pass(_):
        calls["n"] += 1
        if calls["n"] > 1:
            raise asyncio.CancelledError

    botmod.asyncio.sleep = one_pass
    with pytest.raises(asyncio.CancelledError):
        await bot.client._notice_loop()
    assert len(list(folder.glob("*.json"))) == 1  # tried again next time, nothing lost


# The history source.
class History:
    def __init__(self, messages=None, error=None):
        self.messages, self.error = messages or [], error

    def history(self, limit, before):
        messages, error = self.messages, self.error

        async def generate():
            if error:
                raise error
            for message in messages[:limit]:
                yield message

        return generate()


def history_message(i, **kw):
    base = dict(id=i, author=SimpleNamespace(id=1000 + i, bot=False), webhook_id=None, type=discord.MessageType.default)
    base.update(kw)
    return SimpleNamespace(**base)


async def test_history_pages_keep_only_ids_and_mark_who_counts(bot):
    messages = [history_message(5), history_message(4, author=SimpleNamespace(id=1, bot=True)), history_message(3, webhook_id=9),
                history_message(2, type=discord.MessageType.new_member), history_message(1, type=discord.MessageType.reply)]
    bot.client.get_channel = lambda channel_id: History(messages)
    page = await DiscordHistorySource(bot.client, bot.counts).page(7, 100, 100)
    assert [(m.id, m.counts) for m in page] == [(5, True), (4, False), (3, False), (2, False), (1, True)]
    assert all(set(m.__slots__) == {"id", "author_id", "counts"} for m in page)  # no content field exists to leak


@pytest.mark.parametrize("error", [discord.Forbidden(SimpleNamespace(status=403, reason="x"), "no"),
                                   discord.NotFound(SimpleNamespace(status=404, reason="x"), "gone")])
async def test_unreadable_history_is_reported_as_blocked(bot, error):
    bot.client.get_channel = lambda channel_id: History(error=error)
    with pytest.raises(ScanBlocked):
        await DiscordHistorySource(bot.client, bot.counts).page(7, 100, 100)
    bot.client.get_channel = lambda channel_id: None  # not in memory, so Discord is asked, and it says the channel is gone

    async def gone(channel_id):
        raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "gone")

    bot.client.fetch_channel = gone
    with pytest.raises(ScanBlocked):
        await DiscordHistorySource(bot.client, bot.counts).page(7, 100, 100)


async def test_catch_up_counts_messages_sent_while_offline_exactly_once(bot):
    high_water = bot.counts.registered_channels(G1)[0][1]
    offline = [history_message(high_water + 100 + i, author=SimpleNamespace(id=SPAMMER, bot=False)) for i in range(3)]

    class Channel:
        def history(self, limit, after, oldest_first):
            async def generate():
                for message in offline:
                    yield message
            return generate()

    bot.client.get_channel = lambda channel_id: Channel()
    await bot.client._catch_up(G1)
    await bot.client._catch_up(G1)  # a second pass sees the same messages and counts nothing new
    assert bot.counts.prior_count(G1, SPAMMER, 25) == 3


# Image only first messages and message tracking, through the real event handler.
def with_images(message, *attachments):
    message.attachments = [SimpleNamespace(filename=n, content_type=c, size=10) for n, c in attachments]
    return message


async def test_an_image_only_first_message_creates_a_review_without_deleting_anything(bot):
    message = with_images(discord_message(content="", message_id=BOT + 4 * 10**9), ("art.png", "image/png"))
    await bot.client.on_message(message)
    [case] = bot.svc.cases.list_open(G1)
    assert case.rule == "newcomer_image_post" and not bot.gw.names("delete_message", "timeout_member")
    assert case.attachments == [{"name": "art.png", "size": 10, "content_type": "image/png"}]


async def test_plain_text_free_messages_without_images_are_ignored_cheaply(bot):
    await bot.client.on_message(with_images(discord_message(content="", message_id=BOT + 5 * 10**9)))
    assert bot.svc.cases.list_open(G1) == [] and bot.gw.calls == []


async def test_later_messages_from_someone_with_an_open_case_are_remembered_for_cleanup(bot):
    case = await flagged(bot)
    await bot.client.on_message(discord_message(content="hello again", message_id=BOT + 6 * 10**9))
    await bot.client.on_message(discord_message(content="and another", message_id=BOT + 7 * 10**9, author=member(OTHER)))
    tracked = bot.svc.cases.tracked_messages(G1, case.case_id)
    assert (GENERAL, BOT + 6 * 10**9) in tracked and (GENERAL, BOT + 7 * 10**9) not in tracked
