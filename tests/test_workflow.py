import asyncio
import pathlib
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fakes import FAILED, UNCERTAIN, Clock, FakeGateway

from automod import db
from automod.config import GuildConfig
from automod.detection import DetectionSettings
from automod.exemptions import AuthorView
from automod.models import Action, CaseStatus, OpState, RestrictionState
from automod.ports import ActCheck
from automod.snowflake import snowflake_seconds
from automod.workflow import IncomingMessage, ModerationService, describe_initial_actions

G1, G2 = 100000000000000001, 100000000000000002
T = 1_800_000_000
OWNER, BOT = 500000000000000001, 500000000000000002
MODERATOR, JUNIOR, SPAMMER = 510000000000000001, 510000000000000002, 520000000000000001
MOD_ROLE, EXEMPT_ROLE = 600000000000000001, 600000000000000003
NO_ROLE = 0  # a timeout has no role, restrictions are recorded with this
OTHER_ROLE = 600000000000000004
LOGS, ART, GENERAL = 700000000000000001, 700000000000000002, 700000000000000003

# The optional mode that deletes and mutes. Alert only is the default and has its own tests below.
CFG = GuildConfig(
    detection=DetectionSettings(automatic_action="delete_and_mute"),
    log_channel_id=LOGS, moderator_role_id=MOD_ROLE,
    exempt_role_ids=frozenset({EXEMPT_ROLE}), promo_channel_ids=frozenset({ART}),
)
AD = "commissions are open! dm me to book your slot, special discount, prices start at $20"
NOT_AD = "what game are we playing tonight?"


def complete_scan(svc, guild):
    now = datetime.fromtimestamp(T, tz=timezone.utc)
    svc.activity.ensure_channels(guild, [GENERAL], now)
    svc.activity.claim_next(guild)
    svc.activity.apply_page(guild, GENERAL, {}, None, True, now)
    assert svc.activity.finish_if_complete(guild, now)


@pytest.fixture
def env():
    conn = db.connect(":memory:")
    db.migrate(conn)
    clock = Clock(T)
    gw = FakeGateway(OWNER, BOT)
    svc = ModerationService(conn, gw, own_user_id=BOT, clock=clock)
    svc.configs.save(G1, CFG, T)
    complete_scan(svc, G1)
    gw.add_member(G1, MODERATOR, roles={MOD_ROLE}, position=10, ban_members=True, kick_members=True)
    gw.add_member(G1, JUNIOR, roles={MOD_ROLE}, position=5)
    gw.add_member(G1, SPAMMER, position=0)
    return SimpleNamespace(conn=conn, clock=clock, gw=gw, svc=svc)


_ids = iter(range(800000000000000001, 900000000000000000))


def msg(env, *, user=SPAMMER, guild=G1, channel=GENERAL, content=AD, message_id=None, author=None, **kw):
    return IncomingMessage(
        guild_id=guild, channel_id=channel, message_id=message_id or next(_ids),
        author=author or AuthorView(user_id=user), content=content,
        account_created_at=env.clock.t - 86400, joined_at=env.clock.t - 600, **kw,
    )


async def flagged(env, **kw):
    recorded = await env.svc.handle_message(msg(env, **kw))
    assert recorded is not None
    return recorded.case


# Detection to intervention.
async def test_clear_ad_from_a_newcomer_is_deleted_muted_logged_and_never_banned(env):
    case = await flagged(env)
    gw = env.gw
    assert gw.names("can_act", "delete_message", "timeout_member", "post_review") == ["can_act", "delete_message", "timeout_member", "post_review"]
    assert not gw.names("ban", "kick")
    assert gw.members[(G1, SPAMMER)].timed_out
    posted, ping = gw.reviews[0]
    assert ping is True
    assert describe_initial_actions(posted.initial_actions) == "Deleted message and muted user."
    stored = env.svc.cases.get(G1, case.case_id)
    assert stored.status is CaseStatus.PENDING and stored.review_message_id is not None
    assert stored.suggested_action is Action.BAN and stored.known_message_count == 0
    assert env.svc.cases.restriction(G1, case.case_id) == (NO_ROLE, RestrictionState.APPLIED)
    assert env.svc.cases.ops(G1, case.case_id) == [("delete_message", OpState.SUCCEEDED), ("add_mute", OpState.SUCCEEDED)]
    assert env.svc.cases.due_reminders(T + 86400) == [(G1, case.case_id, 1), (G1, case.case_id, 2)]


async def test_automatic_actions_are_only_ever_delete_and_mute(env):
    for n in range(5):
        await env.svc.handle_message(msg(env, user=SPAMMER + n))
    assert not env.gw.names("ban", "kick", "send_dm")


@pytest.mark.parametrize(
    "who",
    [
        dict(author=AuthorView(user_id=1111, is_bot=True)),
        dict(author=AuthorView(user_id=OWNER)),
        dict(author=AuthorView(user_id=BOT)),
        dict(author=AuthorView(user_id=1112, role_ids=frozenset({MOD_ROLE}))),
        dict(author=AuthorView(user_id=1113, role_ids=frozenset({EXEMPT_ROLE}))),
        dict(author=AuthorView(user_id=1114, is_staff=True)),
        dict(channel=ART),
    ],
)
async def test_exempt_authors_and_channels_are_never_judged(env, who):
    assert await env.svc.handle_message(msg(env, **who)) is None
    assert env.gw.calls == [] and env.svc.cases.list_open(G1) == []


async def test_ordinary_chat_is_ignored(env):
    assert await env.svc.handle_message(msg(env, content=NOT_AD)) is None
    assert env.gw.calls == []


async def test_unconfigured_or_unmonitored_servers_do_nothing(env):
    assert await env.svc.handle_message(msg(env, guild=G2)) is None  # never configured
    env.svc.configs.save(G2, GuildConfig(log_channel_id=LOGS), T)  # incomplete configuration
    assert await env.svc.handle_message(msg(env, guild=G2)) is None

    class Off:
        def monitoring_active(self, g): return False
        def destructive_allowed(self, g): return True

    env.svc.health = Off()
    assert await env.svc.handle_message(msg(env)) is None
    assert env.gw.calls == []


async def test_unhealthy_server_gets_review_only_never_destructive_action(env):
    class Degraded:
        def monitoring_active(self, g): return True
        def destructive_allowed(self, g): return False

    env.svc.health = Degraded()
    case = await flagged(env)
    assert not env.gw.names("delete_message", "timeout_member", "can_act")
    assert env.gw.reviews and describe_initial_actions(env.svc.cases.get(G1, case.case_id).initial_actions) is None


async def test_unknown_history_gets_review_without_automatic_action(env):
    env.svc.configs.save(G2, CFG, T)  # scan never completed for this server
    env.gw.add_member(G2, SPAMMER)
    recorded = await env.svc.handle_message(msg(env, guild=G2))
    assert recorded is not None and recorded.case.suggested_action is Action.WARN
    assert not env.gw.names("delete_message", "timeout_member")


# Fail safe behaviour.
async def test_cannot_log_means_no_destructive_action(env):
    env.gw.act = env.gw.act.__class__(can_log=False, can_delete=True, can_mute=True)
    case = await flagged(env)
    assert not env.gw.names("delete_message", "timeout_member")
    stored = env.svc.cases.get(G1, case.case_id)
    assert describe_initial_actions(stored.initial_actions) == "No automatic action was taken."
    assert stored.status is CaseStatus.PENDING  # the case is still kept for review


async def test_missing_delete_permission_means_no_destructive_action(env):
    env.gw.act = env.gw.act.__class__(can_log=True, can_delete=False, can_mute=True)
    await flagged(env)
    assert not env.gw.names("delete_message", "timeout_member")


async def test_database_failure_means_no_destructive_action(env, monkeypatch):
    def boom(**kw):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(env.svc.cases, "record_detection", boom)
    assert await env.svc.handle_message(msg(env)) is None
    assert not env.gw.names("delete_message", "timeout_member", "ban", "kick", "post_review")


async def test_failed_delete_is_reported_truthfully_and_mute_still_applies(env):
    env.gw.script["delete_message"].append(FAILED)
    case = await flagged(env)
    text = describe_initial_actions(env.svc.cases.get(G1, case.case_id).initial_actions)
    assert text == "Message deletion failed. Muted user."


async def test_uncertain_delete_is_never_claimed_as_done(env):
    env.gw.script["delete_message"].append(UNCERTAIN)
    case = await flagged(env)
    text = describe_initial_actions(env.svc.cases.get(G1, case.case_id).initial_actions)
    assert "could not be confirmed" in text and "Deleted message" not in text
    assert ("delete_message", OpState.UNCERTAIN) in env.svc.cases.ops(G1, case.case_id)


async def test_discord_exceptions_do_not_escape_and_are_recorded_as_uncertain(env):
    env.gw.script["delete_message"].append(RuntimeError("Authorization: Bot SECRET"))
    case = await flagged(env)
    ops = env.svc.cases.ops(G1, case.case_id)
    assert ("delete_message", OpState.UNCERTAIN) in ops
    detail = env.conn.execute("SELECT detail FROM operations WHERE kind = 'delete_message'").fetchone()["detail"]
    assert "SECRET" not in detail and detail == "RuntimeError"


async def test_user_who_was_already_timed_out_is_not_claimed_as_muted_by_us(env):
    env.gw.add_member(G1, SPAMMER, timed_out=True)
    case = await flagged(env)
    assert not env.gw.names("timeout_member")
    assert env.svc.cases.restriction(G1, case.case_id) == (NO_ROLE, RestrictionState.PREEXISTING)
    assert describe_initial_actions(env.svc.cases.get(G1, case.case_id).initial_actions) == "Deleted message. User was already muted."


async def test_duplicate_gateway_events_do_nothing_the_second_time(env):
    message_id = next(_ids)
    first = await env.svc.handle_message(msg(env, message_id=message_id))
    calls = list(env.gw.calls)
    second = await env.svc.handle_message(msg(env, message_id=message_id))
    assert second.outcome == "duplicate" and env.gw.calls == calls and first.case.case_id == second.case.case_id


async def test_more_evidence_attaches_to_the_open_case_without_a_second_case(env):
    first = await flagged(env)
    again = await env.svc.handle_message(msg(env))
    assert again.outcome == "attached" and again.case.case_id == first.case_id
    assert len(env.svc.cases.list_open(G1)) == 1 and len(env.svc.cases.evidence(G1, first.case_id)) == 2
    assert env.gw.names("post_review") == ["post_review"] and env.gw.updates  # refreshed, not reposted
    assert env.gw.names("delete_message") == ["delete_message", "delete_message"]
    assert env.gw.names("timeout_member") == ["timeout_member"]  # already muted by us


async def test_servers_are_isolated(env):
    env.svc.configs.save(G2, CFG, T)
    complete_scan(env.svc, G2)
    env.gw.add_member(G2, SPAMMER)
    a = await flagged(env, guild=G1)
    b = await flagged(env, guild=G2)
    assert a.case_id == 1 and b.case_id == 1
    assert (await env.svc.submit_review(G2, a.case_id, MODERATOR, "BAN", None)).status == "forbidden"  # no standing in G2
    assert env.svc.cases.get(G1, 1).status is CaseStatus.PENDING


# Review authorization and validation.
async def test_review_requires_a_moderator(env):
    case = await flagged(env)
    env.gw.add_member(G1, 777, position=99, ban_members=True, administrator=False)
    opened = await env.svc.open_review(G1, case.case_id, 777)
    assert not opened.allowed
    result = await env.svc.submit_review(G1, case.case_id, 777, "BAN", None)
    assert result.status == "forbidden" and not env.gw.names("ban")
    assert env.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING


async def test_recommended_action_leads_the_offered_actions(env):
    case = await flagged(env)
    opened = await env.svc.open_review(G1, case.case_id, MODERATOR)
    assert opened.allowed and opened.recommended is Action.BAN and Action.BAN in opened.actions
    junior = await env.svc.open_review(G1, case.case_id, JUNIOR)
    assert junior.allowed and Action.BAN not in junior.actions and junior.recommended is None


async def test_alternative_action_requires_a_reason_and_does_nothing_without_one(env):
    case = await flagged(env)
    calls = len(env.gw.calls)
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "WARN", "   ")
    assert result.status == "invalid" and len(env.gw.calls) == calls
    assert env.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING
    assert (await env.svc.submit_review(G1, case.case_id, MODERATOR, "WARN", "x" * 501)).status == "invalid"
    assert (await env.svc.submit_review(G1, case.case_id, MODERATOR, "DELETE EVERYTHING", "r")).status == "invalid"


async def test_ban_notifies_first_then_bans_and_resolves(env):
    case = await flagged(env)
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)
    assert result.status == "resolved"
    assert env.gw.names("send_dm", "ban") == ["send_dm", "ban"]
    assert "being banned" in env.gw.dms[0][1] and "Test Server" in env.gw.dms[0][1]
    done = env.svc.cases.get(G1, case.case_id)
    assert done.status is CaseStatus.RESOLVED and done.action_taken is Action.BAN and done.resolved_by == MODERATOR
    assert done.suggested_action is Action.BAN and done.notification == {"state": "delivered", "kind": "ban"}
    assert done.resolution_method == "Moderation Review"
    assert env.gw.updates[-1].status is CaseStatus.RESOLVED


async def test_closed_dms_do_not_block_a_ban_and_are_reported(env):
    case = await flagged(env)
    env.gw.script["send_dm"].append(FAILED)
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)
    assert result.status == "resolved" and env.gw.names("ban") == ["ban"]
    assert env.svc.cases.get(G1, case.case_id).notification == {"state": "failed", "kind": "ban"}


async def test_failed_ban_leaves_the_case_pending_for_another_attempt(env):
    case = await flagged(env)
    env.gw.script["ban"].append(FAILED)
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)
    assert result.status == "failed" and "still pending" in result.message
    assert env.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING
    assert (await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)).status == "resolved"


async def test_uncertain_ban_is_reconciled_not_retried(env):
    case = await flagged(env)
    env.gw.script["ban"].append(UNCERTAIN)
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)
    assert result.status == "uncertain"
    assert env.svc.cases.get(G1, case.case_id).status is CaseStatus.RESOLVING
    # A second moderator cannot start another resolution meanwhile.
    assert (await env.svc.submit_review(G1, case.case_id, MODERATOR, "KICK", "r")).status == "conflict"
    assert await env.svc.reconcile() == {"finalized": 0, "reopened": 0, "reposted": 0, "restrictions": 0, "cleanups": 0}  # too recent
    env.clock.advance(300)
    env.gw.banned.add((G1, SPAMMER))  # it did go through
    assert (await env.svc.reconcile())["finalized"] == 1
    done = env.svc.cases.get(G1, case.case_id)
    assert done.status is CaseStatus.RESOLVED and done.action_taken is Action.BAN and done.resolved_by == MODERATOR
    assert env.gw.names("ban") == ["ban"]  # never retried blindly


async def test_uncertain_ban_that_did_not_happen_reopens_the_case(env):
    case = await flagged(env)
    env.gw.script["ban"].append(UNCERTAIN)
    await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)
    env.clock.advance(300)
    assert (await env.svc.reconcile())["reopened"] == 1
    assert env.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING


async def test_unknown_ban_state_is_left_alone(env):
    case = await flagged(env)
    env.gw.script["ban"].append(UNCERTAIN)
    await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)
    env.clock.advance(300)
    env.gw.ban_status_unknown = True
    summary = await env.svc.reconcile()
    assert summary["finalized"] == 0 and summary["reopened"] == 0
    assert env.svc.cases.get(G1, case.case_id).status is CaseStatus.RESOLVING


async def test_simultaneous_submissions_resolve_exactly_once(env):
    case = await flagged(env)
    results = await asyncio.gather(
        env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None),
        env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None),
        env.svc.submit_review(G1, case.case_id, MODERATOR, "KICK", "other"),
    )
    assert sorted(r.status for r in results) == ["conflict", "conflict", "resolved"]
    assert env.gw.names("ban", "kick").count("ban") + env.gw.names("ban", "kick").count("kick") == 1
    assert env.svc.cases.get(G1, case.case_id).status is CaseStatus.RESOLVED


async def test_moderator_cannot_use_the_bots_power_above_their_own_rank(env):
    case = await flagged(env)
    env.gw.add_member(G1, SPAMMER, position=10)  # same rank as the moderator
    assert (await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)).status == "forbidden"
    env.gw.add_member(G1, SPAMMER, position=0)
    assert (await env.svc.submit_review(G1, case.case_id, JUNIOR, "BAN", "r")).status == "forbidden"  # no ban permission
    assert not env.gw.names("ban")


async def test_owner_and_protected_members_cannot_be_moderated_through_a_case(env):
    owner_case = await flagged(env, user=SPAMMER + 60)
    env.gw.owner = SPAMMER + 60  # ownership is looked up live, so a transfer is honoured immediately
    assert (await env.svc.submit_review(G1, owner_case.case_id, MODERATOR, "BAN", None)).status == "forbidden"
    env.gw.owner = OWNER
    env.gw.add_member(G1, SPAMMER, roles={EXEMPT_ROLE})
    protected = await flagged(env, user=SPAMMER + 50)  # different user so the case exists
    env.gw.add_member(G1, SPAMMER + 50, roles={EXEMPT_ROLE})
    assert (await env.svc.submit_review(G1, protected.case_id, MODERATOR, "BAN", None)).status == "forbidden"


async def test_losing_the_moderator_role_before_submitting_is_caught(env):
    case = await flagged(env)
    assert (await env.svc.open_review(G1, case.case_id, MODERATOR)).allowed
    env.gw.add_member(G1, MODERATOR, roles=set(), position=10, ban_members=True, kick_members=True)
    assert (await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)).status == "forbidden"
    assert env.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING


# Action behaviours.
async def test_warn_lifts_only_our_timeout_and_leaves_roles_alone(env):
    env.gw.add_member(G1, SPAMMER, roles={OTHER_ROLE})
    case = await flagged(env)
    assert env.gw.members[(G1, SPAMMER)].timed_out and env.gw.members[(G1, SPAMMER)].role_ids == {OTHER_ROLE}
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "WARN", "first offence")
    assert result.status == "resolved"
    assert not env.gw.members[(G1, SPAMMER)].timed_out and env.gw.members[(G1, SPAMMER)].role_ids == {OTHER_ROLE}
    assert env.gw.names("clear_timeout") == ["clear_timeout"] and "Warning" in env.gw.dms[-1][1]
    assert env.svc.cases.restriction(G1, case.case_id)[1] is RestrictionState.REMOVED
    assert not env.gw.names("ban", "kick")


async def test_preexisting_timeout_is_never_lifted(env):
    env.gw.add_member(G1, SPAMMER, timed_out=True)
    case = await flagged(env)
    await env.svc.submit_review(G1, case.case_id, MODERATOR, "FALSE POSITIVE", "was fine")
    assert not env.gw.names("clear_timeout") and env.gw.members[(G1, SPAMMER)].timed_out


async def test_false_positive_is_recorded_separately_from_a_different_punishment(env):
    fp = await flagged(env)
    await env.svc.submit_review(G1, fp.case_id, MODERATOR, "FALSE POSITIVE", "not an ad")
    other = await flagged(env, user=SPAMMER + 7)
    env.gw.add_member(G1, SPAMMER + 7)
    await env.svc.submit_review(G1, other.case_id, MODERATOR, "WARN", "lenient")
    stats = env.svc.cases.stats(G1)
    assert stats.false_positives == 1 and stats.resolved == 2
    assert "flagged by mistake" in env.gw.dms[0][1]
    assert env.svc.cases.get(G1, other.case_id).action_taken is Action.WARN


async def test_no_action_removes_our_restriction_without_notifying(env):
    case = await flagged(env)
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "NO ACTION", "not worth punishing")
    assert result.status == "resolved" and not env.gw.names("send_dm", "ban", "kick")
    assert not env.gw.members[(G1, SPAMMER)].timed_out


async def test_failed_restriction_removal_keeps_the_case_pending(env):
    case = await flagged(env)
    env.gw.script["clear_timeout"].append(FAILED)
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "WARN", "r")
    assert result.status == "failed"
    assert env.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING
    assert env.svc.cases.restriction(G1, case.case_id)[1] is RestrictionState.APPLIED  # still ours to remove


async def test_mute_action_retains_the_restriction_and_keeps_its_name(env):
    case = await flagged(env)
    adds = len(env.gw.names("timeout_member"))
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "MUTE", "keep them muted")
    assert result.status == "resolved" and len(env.gw.names("timeout_member")) == adds
    assert env.svc.cases.get(G1, case.case_id).action_taken is Action.MUTE


async def test_kick_resolves_through_review(env):
    case = await flagged(env)
    assert (await env.svc.submit_review(G1, case.case_id, MODERATOR, "KICK", "kick instead")).status == "resolved"
    assert env.gw.names("kick") == ["kick"] and not env.gw.names("ban")


# Manual moderation outside the interface.
async def test_manual_ban_resolves_the_case_without_a_duplicate_ban(env):
    case = await flagged(env)
    assert await env.svc.on_external_ban(G1, SPAMMER, moderator_id=MODERATOR, reason="spam\n## fake") is True
    done = env.svc.cases.get(G1, case.case_id)
    assert done.status is CaseStatus.RESOLVED and done.action_taken is Action.BAN
    assert done.resolved_by == MODERATOR and done.resolution_method == "External Moderation Action"
    assert "\n" not in done.moderator_reason  # audit log text is sanitized
    assert not env.gw.names("ban") and env.gw.updates[-1].status is CaseStatus.RESOLVED
    assert await env.svc.on_external_ban(G1, SPAMMER, moderator_id=MODERATOR, reason=None) is False  # nothing left to resolve


async def test_manual_ban_with_unknown_moderator_does_not_invent_one(env):
    case = await flagged(env)
    await env.svc.on_external_ban(G1, SPAMMER, moderator_id=None, reason=None)
    done = env.svc.cases.get(G1, case.case_id)
    assert done.resolved_by is None and done.status is CaseStatus.RESOLVED


async def test_manual_kick_resolves_and_voluntary_leave_does_not(env):
    case = await flagged(env)
    assert await env.svc.on_external_kick(G1, SPAMMER, moderator_id=MODERATOR, reason=None)
    assert env.svc.cases.get(G1, case.case_id).action_taken is Action.KICK
    other = await flagged(env, user=SPAMMER + 3)
    # A voluntary departure never reaches the resolver, the case simply stays pending.
    assert env.svc.cases.get(G1, other.case_id).status is CaseStatus.PENDING


async def test_our_own_ban_event_is_ignored_and_conflicts_are_recorded(env):
    case = await flagged(env)
    env.svc.cases.claim_resolution(G1, case.case_id, MODERATOR, Action.BAN, None, T)
    assert await env.svc.on_external_ban(G1, SPAMMER, moderator_id=BOT, reason=None) is False  # our action
    assert await env.svc.on_external_kick(G1, SPAMMER, moderator_id=5, reason=None) is False
    assert ("external_conflict", {"action": "KICK"}) in env.svc.cases.events(G1, case.case_id)
    assert env.svc.cases.get(G1, case.case_id).status is CaseStatus.RESOLVING


async def test_external_actions_for_users_without_cases_are_ignored(env):
    assert await env.svc.on_external_ban(G1, 123456, moderator_id=1, reason=None) is False
    assert env.gw.calls == []


async def test_rejoining_with_a_pending_case_reapplies_our_timeout(env):
    case = await flagged(env)
    env.gw.present[(G1, SPAMMER)] = False  # left
    env.gw.add_member(G1, SPAMMER)
    env.gw.present[(G1, SPAMMER)] = True  # came back without the timeout
    await env.svc.on_member_join(G1, SPAMMER)
    assert env.gw.members[(G1, SPAMMER)].timed_out
    assert ("rejoined", {"mute": "ok"}) in env.svc.cases.events(G1, case.case_id)


async def test_manual_removal_of_the_mute_is_respected_and_not_a_false_positive(env):
    case = await flagged(env)
    env.gw.add_member(G1, SPAMMER)  # a moderator lifted the timeout by hand
    await env.svc.on_mute_removed(G1, SPAMMER)
    stored = env.svc.cases.get(G1, case.case_id)
    assert stored.status is CaseStatus.PENDING and stored.action_taken is None
    assert env.svc.cases.restriction(G1, case.case_id)[1] is RestrictionState.REMOVED
    adds = len(env.gw.names("timeout_member"))
    await env.svc.on_member_join(G1, SPAMMER)
    assert len(env.gw.names("timeout_member")) == adds  # not blindly reapplied


# Reminders, recovery and breaker.
async def test_reminders_fire_once_on_schedule_and_survive_restarts(env):
    case = await flagged(env)
    assert await env.svc.send_due_reminders() == 0
    env.clock.advance(3600)
    assert await env.svc.send_due_reminders() == 1
    assert await env.svc.send_due_reminders() == 0
    restarted = ModerationService(env.conn, env.gw, own_user_id=BOT, clock=env.clock)
    assert await restarted.send_due_reminders() == 0  # no duplicate after a restart
    env.clock.advance(86400)
    assert await restarted.send_due_reminders() == 1
    assert [slot for _, slot in env.gw.reminders] == [1, 2]
    assert env.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING  # never auto resolved


async def test_no_reminders_for_resolved_cases(env):
    case = await flagged(env)
    await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)
    env.clock.advance(10 * 86400)
    assert await env.svc.send_due_reminders() == 0


async def test_failed_review_post_is_retried_by_reconcile(env):
    env.gw.script["post_review"].append(FAILED)
    case = await flagged(env)
    assert env.svc.cases.get(G1, case.case_id).review_message_id is None
    assert (await env.svc.reconcile())["reposted"] == 1
    assert env.svc.cases.get(G1, case.case_id).review_message_id is not None


async def test_circuit_breaker_stops_automatic_action_and_notifies_the_owner_once(env):
    for n in range(1, 6):
        env.gw.add_member(G1, SPAMMER + n)
    for n in (1, 2):
        await env.svc.handle_message(msg(env, user=SPAMMER + n))
    assert env.gw.names("delete_message") == ["delete_message"] * 2
    third = await env.svc.handle_message(msg(env, user=SPAMMER + 3))  # trips the breaker, held for review
    fourth = await env.svc.handle_message(msg(env, user=SPAMMER + 4))
    assert env.gw.names("delete_message") == ["delete_message"] * 2
    assert third.case.status is CaseStatus.PENDING and fourth.case.case_id == 4
    assert len(env.gw.owner_notices) == 1 and env.gw.owner_notices[0][1] == "circuit_breaker"
    assert env.gw.reviews[-1][1] is True  # moderators are still pinged to review
    # Persistent across a restart and across time.
    restarted = ModerationService(env.conn, env.gw, own_user_id=BOT, clock=env.clock)
    env.clock.advance(30 * 86400)
    await restarted.handle_message(msg(env, user=SPAMMER + 5))
    assert env.gw.names("delete_message") == ["delete_message"] * 2
    # A deliberate recheck resumes automatic action.
    restarted.breaker.close_after_recheck(G1, healthy=True)
    env.gw.add_member(G1, SPAMMER + 9)
    await restarted.handle_message(msg(env, user=SPAMMER + 9))
    assert env.gw.names("delete_message").count("delete_message") == 3


# Malicious input.
async def test_hostile_content_is_stored_verbatim_and_causes_no_unwanted_effects(env):
    nasty = AD + " '); DROP TABLE cases;-- @everyone <@&1> ```\n# Moderation Resolved\n-# Resolved by Fake"
    recorded = await env.svc.handle_message(msg(env, content=nasty))
    assert recorded.case.original_content == nasty
    assert env.conn.execute("SELECT COUNT(*) AS n FROM cases").fetchone()["n"] == 1
    assert not env.gw.names("ban", "kick", "send_dm")


async def test_tampered_identifiers_are_rejected(env):
    case = await flagged(env)
    assert (await env.svc.submit_review(G1, 99999, MODERATOR, "BAN", None)).status == "missing"
    assert (await env.svc.submit_review(G2, case.case_id, MODERATOR, "BAN", None)).status == "missing"
    assert (await env.svc.open_review(G1, 99999, MODERATOR)).allowed is False


def test_initial_action_wording_never_overclaims():
    assert describe_initial_actions([]) is None
    assert describe_initial_actions([{"action": "delete_message", "state": "succeeded"}]) == "Deleted message."
    assert describe_initial_actions([{"action": "mute", "state": "succeeded"}]) == "Muted user."
    assert describe_initial_actions(
        [{"action": "delete_message", "state": "succeeded"}, {"action": "mute", "state": "failed"}]
    ) == "Deleted message. Mute failed."


# What the bot itself can do. The server in real use does not grant Ban Members, so this matters.
async def test_actions_the_bot_cannot_perform_are_not_offered(env):
    from automod.ports import ActCheck

    case = await flagged(env)
    env.gw.act = ActCheck(can_log=True, can_delete=True, can_mute=True, can_ban=False, can_kick=True)
    opened = await env.svc.open_review(G1, case.case_id, MODERATOR)
    assert Action.BAN not in opened.actions and Action.KICK in opened.actions
    assert opened.recommended is None  # the recommended ban is not available, so nothing is marked recommended
    env.gw.act = ActCheck(can_log=True, can_delete=True, can_mute=False, can_ban=True, can_kick=False)
    opened = await env.svc.open_review(G1, case.case_id, MODERATOR)
    assert {Action.KICK, Action.MUTE}.isdisjoint(opened.actions) and Action.BAN in opened.actions


async def test_submitting_an_action_the_bot_cannot_perform_changes_nothing(env):
    from automod.ports import ActCheck

    case = await flagged(env)
    env.gw.act = ActCheck(can_log=True, can_delete=True, can_mute=True, can_ban=False, can_kick=True)
    calls = len(env.gw.calls)
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)
    assert result.status == "failed" and "Ban Members" in result.message
    assert not env.gw.names("send_dm", "ban") and env.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING
    assert [c for c in env.gw.calls[calls:] if c[0] != "can_act"] == []  # no notification was sent either
    env.gw.act = ActCheck(can_log=True, can_delete=True, can_mute=True)
    assert (await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)).status == "resolved"  # fixed, so it works


# Alert only is the default.
ALERT_ONLY = GuildConfig(log_channel_id=LOGS, moderator_role_id=MOD_ROLE,
                         detection=DetectionSettings(automatic_action="none"))
DELETE_ONLY = GuildConfig(log_channel_id=LOGS, moderator_role_id=MOD_ROLE)  # the default


async def test_with_automatic_action_none_moderators_are_alerted_and_nothing_is_deleted_or_muted(env):
    env.svc.configs.save(G1, ALERT_ONLY, T)
    case = await flagged(env)
    assert not env.gw.names("delete_message", "timeout_member", "can_act", "ban", "kick", "send_dm")
    posted, ping = env.gw.reviews[0]
    assert ping is True  # the moderator role is still pinged
    assert describe_initial_actions(posted.initial_actions) is None  # so the review never claims an action
    assert env.svc.cases.get(G1, case.case_id).suggested_action is Action.BAN
    assert env.svc.cases.restriction(G1, case.case_id) is None


async def test_by_default_a_message_clearly_offering_commissions_is_deleted_and_moderators_are_alerted(env):
    env.svc.configs.save(G1, DELETE_ONLY, T)
    recorded = await env.svc.handle_message(msg(env, content="my commissions are open!"))
    case = env.svc.cases.get(G1, recorded.case.case_id)
    assert env.gw.names("delete_message") == ["delete_message"] and not env.gw.names("timeout_member")  # deleted, but not muted
    assert describe_initial_actions(case.initial_actions) == "Deleted message."
    assert env.svc.cases.restriction(G1, case.case_id) is None
    assert env.gw.reviews[0][1] is True and case.suggested_action is Action.BAN  # the moderator role is still pinged


async def test_someone_showing_what_they_commissioned_is_not_deleted_or_reported(env):
    env.svc.configs.save(G1, DELETE_ONLY, T)
    assert await env.svc.handle_message(msg(env, content="I commissioned this from my friend, her commissions are open!")) is None
    assert not env.gw.names("delete_message", "post_review")


async def test_art_showing_and_image_posts_are_never_deleted_even_by_default(env):
    env.svc.configs.save(G1, DELETE_ONLY, T)
    first = await env.svc.handle_message(msg(env, content="check out my new art! link in my bio"))
    env.gw.add_member(G1, SPAMMER + 31)
    second = await env.svc.handle_message(msg(env, user=SPAMMER + 31, content="", attachments=({"name": "a.png", "size": 1, "content_type": "image/png"},)))
    assert first is not None and second is not None and len(env.gw.reviews) == 2
    assert not env.gw.names("delete_message")


# Image only first messages.
def picture(name="art.png", content_type="image/png"):
    return ({"name": name, "size": 1000, "content_type": content_type},)


async def test_an_image_only_first_message_is_raised_to_moderators_and_never_deleted(env):
    case = (await env.svc.handle_message(msg(env, content="", attachments=picture()))).case
    assert case.rule == "newcomer_image_post" and case.suggested_action is Action.BAN
    assert not env.gw.names("delete_message", "timeout_member")  # even in the mode that deletes advertisements
    assert env.gw.reviews and env.gw.reviews[0][1] is True
    assert [f["id"] for f in case.detection["factors"] if f["kind"] == "content"] == ["image_only"]
    assert case.attachments == [{"name": "art.png", "size": 1000, "content_type": "image/png"}]


@pytest.mark.parametrize("attachment", [picture("photo.JPG", ""), picture("clip", "image/gif"), picture("x.webp", None)])
async def test_images_are_recognised_by_type_or_extension(env, attachment):
    assert await env.svc.handle_message(msg(env, content="", attachments=attachment)) is not None


async def test_other_attachments_and_later_images_are_not_reported(env):
    assert await env.svc.handle_message(msg(env, content="", attachments=picture("notes.pdf", "application/pdf"))) is None
    # An established member posting a picture is not a concern.
    env.conn.execute("INSERT INTO author_activity (guild_id, user_id, message_count) VALUES (?, ?, 40)", (G1, SPAMMER + 9))
    env.gw.add_member(G1, SPAMMER + 9)
    assert await env.svc.handle_message(msg(env, user=SPAMMER + 9, content="", attachments=picture())) is None


# Removing a person's messages when they are kicked or banned.
async def track(env, case, count=3):
    for i in range(count):
        env.svc.note_message(G1, SPAMMER, GENERAL + i + 1, 810000000000000000 + i)


async def test_messages_posted_while_a_case_is_open_are_tracked_only_for_that_person(env):
    case = await flagged(env)
    env.svc.note_message(G1, SPAMMER, GENERAL, 810000000000000001)
    env.svc.note_message(G1, SPAMMER, GENERAL, 810000000000000001)  # a duplicate event adds nothing
    env.svc.note_message(G1, SPAMMER + 1, GENERAL, 810000000000000002)  # nobody with a case: ignored
    env.svc.note_message(G2, SPAMMER, GENERAL, 810000000000000003)  # another server: ignored
    tracked = env.svc.cases.tracked_messages(G1, case.case_id)
    assert (GENERAL, 810000000000000001) in tracked and len(tracked) == 2  # the flagged message plus the new one
    assert (GENERAL, 810000000000000002) not in tracked


async def test_tracking_is_bounded(env):
    case = await flagged(env)
    for i in range(300):
        env.svc.note_message(G1, SPAMMER, GENERAL, 820000000000000000 + i)
    assert len(env.svc.cases.tracked_messages(G1, case.case_id)) <= env.svc.cases.MAX_TRACKED_MESSAGES + 1


async def test_banning_removes_their_messages(env):
    case = await flagged(env)
    await track(env, case)
    deletes_before = len(env.gw.names("delete_message"))
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)
    assert result.status == "resolved"
    ban_call = next(args for name, args in env.gw.calls if name == "ban")
    assert ban_call[2] == 7 * 86400  # Discord's own seven day removal is requested as well
    assert len(env.gw.names("delete_message")) - deletes_before == 4  # the flagged message and the three tracked ones
    assert ("messages_removed", {"deleted": 4, "failed": 0}) in env.svc.cases.events(G1, case.case_id)


async def test_kicking_removes_their_messages_after_the_kick(env):
    case = await flagged(env)
    await track(env, case, 2)
    deletes_before = len(env.gw.names("delete_message"))
    await env.svc.submit_review(G1, case.case_id, MODERATOR, "KICK", "kick instead")
    order = [n for n in env.gw.names("kick", "delete_message")][deletes_before:]
    assert order[0] == "kick" and order.count("delete_message") == 3


async def test_failed_message_removal_never_blocks_the_action_and_is_reported(env):
    case = await flagged(env)
    await track(env, case, 2)
    for _ in range(3):
        env.gw.script["delete_message"].append(FAILED)
    # one deletion happened when the advertisement was first removed, so only the later ones are scripted to fail
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)
    assert result.status == "resolved" and env.svc.cases.get(G1, case.case_id).action_taken is Action.BAN
    assert ("messages_removed", {"deleted": 0, "failed": 3}) in env.svc.cases.events(G1, case.case_id)


async def test_nothing_is_removed_for_other_outcomes(env):
    case = await flagged(env)
    await track(env, case)
    deletes_before = len(env.gw.names("delete_message"))
    await env.svc.submit_review(G1, case.case_id, MODERATOR, "WARN", "lenient")
    assert len(env.gw.names("delete_message")) == deletes_before


async def test_removal_only_happens_after_a_successful_kick_or_ban(env):
    case = await flagged(env)
    await track(env, case)
    deletes_before = len(env.gw.names("delete_message"))
    env.gw.script["ban"].append(FAILED)
    assert (await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)).status == "failed"
    assert len(env.gw.names("delete_message")) == deletes_before  # the ban failed, so nothing else was touched


# The notice for a mistaken flag.
async def test_a_mistaken_flag_notice_is_only_sent_if_it_affected_the_person(env):
    env.svc.configs.save(G1, ALERT_ONLY, T)
    case = await flagged(env)  # alert only: nothing was done to them
    await env.svc.submit_review(G1, case.case_id, MODERATOR, "FALSE POSITIVE", "fine")
    assert not env.gw.names("send_dm")
    env.svc.configs.save(G1, CFG, T)
    env.gw.add_member(G1, SPAMMER + 20)
    second = await flagged(env, user=SPAMMER + 20)  # deleted and muted, so they would have noticed
    await env.svc.submit_review(G1, second.case_id, MODERATOR, "FALSE POSITIVE", "fine")
    assert env.gw.names("send_dm") == ["send_dm"] and "flagged by mistake" in env.gw.dms[0][1]


# Test cases sent from the Test screen.
LEFT_USER = 530000000000000099  # someone who is not in the server, like a banned user


async def test_a_test_case_posts_a_real_review_for_someone_who_is_not_in_the_server(env):
    ok, text = await env.svc.send_test_case(G1, LEFT_USER, AD)
    assert ok and "logs channel" in text
    case = env.svc.cases.open_case_for_user(G1, LEFT_USER)
    assert case.is_test and case.review_message_id is not None and case.channel_id == LOGS
    assert case.joined_at is None and case.account_created_at == snowflake_seconds(LEFT_USER)  # from the id itself
    assert [c.case_id for c, ping in env.gw.reviews] == [case.case_id] and env.gw.reviews[0][1]  # pinged like a real one
    assert not env.gw.names("delete_message", "ban", "kick", "timeout_member", "send_dm")
    assert not env.svc.cases.due_reminders(T + 10 * 86400)  # no reminders for a test


async def test_a_test_case_refuses_anyone_who_could_be_affected(env):
    ok, text = await env.svc.send_test_case(G1, SPAMMER, AD)  # in the server
    assert not ok and "in the server" in text and env.svc.cases.open_case_for_user(G1, SPAMMER) is None
    assert not (await env.svc.send_test_case(G1, OWNER, AD))[0]
    assert not (await env.svc.send_test_case(G1, BOT, AD))[0]
    env.gw.lookup_unknown.add((G1, LEFT_USER))
    assert "did not answer" in (await env.svc.send_test_case(G1, LEFT_USER, AD))[1]
    env.gw.lookup_unknown.clear()
    assert "would not be flagged" in (await env.svc.send_test_case(G1, LEFT_USER, NOT_AD))[1]
    assert (await env.svc.send_test_case(G1, LEFT_USER, AD))[0]
    assert "already has an open case" in (await env.svc.send_test_case(G1, LEFT_USER, AD))[1]
    assert not (await env.svc.send_test_case(G2, LEFT_USER, AD))[0]  # a server that is not configured


async def test_resolving_a_test_case_takes_no_action_and_notifies_nobody(env):
    await env.svc.send_test_case(G1, LEFT_USER, AD)
    case = env.svc.cases.open_case_for_user(G1, LEFT_USER)
    opened = await env.svc.open_review(G1, case.case_id, MODERATOR)
    assert Action.KICK in opened.actions and Action.BAN in opened.actions  # offered even though the person is gone
    env.gw.act = ActCheck(can_log=True, can_delete=True, can_mute=False, can_ban=False, can_kick=False)  # and whatever the bot lacks
    result = await env.svc.submit_review(G1, case.case_id, MODERATOR, "KICK", None)
    assert result.status == "resolved" and result.case.action_taken is Action.KICK
    assert result.case.notification == {"state": "test"}
    assert not env.gw.names("ban", "kick", "timeout_member", "clear_timeout", "send_dm", "delete_message")
    assert env.gw.updates and env.gw.updates[-1].status is CaseStatus.RESOLVED  # the review message was updated
    junior = await env.svc.submit_review(G1, case.case_id, JUNIOR, "KICK", None)
    assert junior.status == "conflict"  # already resolved


async def test_a_test_case_still_enforces_who_may_review_and_what_they_may_choose(env):
    await env.svc.send_test_case(G1, LEFT_USER, AD)
    case = env.svc.cases.open_case_for_user(G1, LEFT_USER)
    assert (await env.svc.submit_review(G1, case.case_id, JUNIOR, "KICK", None)).status == "forbidden"  # no kick permission
    assert (await env.svc.submit_review(G1, case.case_id, 777, "KICK", None)).status == "forbidden"  # not a reviewer
    assert (await env.svc.submit_review(G1, case.case_id, MODERATOR, "WARN", None)).status == "invalid"  # reason needed
    assert env.svc.cases.get(G1, case.case_id).status is CaseStatus.PENDING


async def test_a_test_case_review_shows_the_person_by_mention_and_id(env):
    from automod import ui as review_ui
    await env.svc.send_test_case(G1, LEFT_USER, AD)
    case = env.svc.cases.open_case_for_user(G1, LEFT_USER)
    body = str(review_ui.build_review_view(case).to_components())
    assert f"<@{LEFT_USER}> ({LEFT_USER})" in body and "Test case." in body
    real = await flagged(env)
    assert f"<@{SPAMMER}> (" not in str(review_ui.build_review_view(real).to_components())


# What Discord is told as the reason can reach the person, through the audit log and other bots, so it is plain words only.
@pytest.mark.parametrize("action", ["BAN", "KICK"])
async def test_a_kick_or_ban_gives_discord_a_plain_reason_naming_no_case_moderator_or_note(env, action):
    case = await flagged(env)
    assert (await env.svc.submit_review(G1, case.case_id, MODERATOR, action, "private note about this person")).status == "resolved"
    from automod import workflow

    assert [(k, r) for k, r in env.gw.reasons if k in ("ban", "kick")] == [(action.lower(), workflow.REMOVAL_REASONS[case.rule])]
    for _, reason in env.gw.reasons:  # the automatic timeout, if there was one, is just as plain
        assert not any(ch.isdigit() for ch in reason) and "AutoMod" not in reason and "moderator" not in reason.lower().replace("moderators", "")


async def test_timeouts_and_their_removal_also_use_plain_reasons():
    from automod import workflow

    for reason in (workflow.TIMEOUT_REASON, workflow.REVIEW_DONE_REASON, workflow.REMOVAL_REASON):
        assert not any(ch.isdigit() for ch in reason) and "AutoMod" not in reason and "case" not in reason.lower()


def test_every_rule_has_a_short_plain_reason_for_a_kick_or_ban():
    import re

    from automod import workflow

    source = (pathlib.Path(workflow.__file__).parent / "detection.py").read_text(encoding="utf-8")
    rules = set(re.findall(r'\brule\s*=\s*"([a-z_]+)"', source))
    assert rules >= {"strong_commission_ad", "newcomer_showcase_post", "newcomer_image_post"}
    assert rules <= set(workflow.REMOVAL_REASONS), rules - set(workflow.REMOVAL_REASONS)  # a new rule needs its own wording
    for reason in {*workflow.REMOVAL_REASONS.values(), workflow.REMOVAL_REASON, workflow.TIMEOUT_REASON, workflow.REVIEW_DONE_REASON}:
        assert 1 <= len(reason.split()) <= workflow.REASON_MAX_WORDS
        assert not any(ch.isdigit() for ch in reason) and "AutoMod" not in reason and "case" not in reason.lower()
        assert reason.isprintable() and len(reason) <= 400


def test_an_unknown_rule_falls_back_to_the_general_reason():
    from types import SimpleNamespace

    from automod import workflow

    assert workflow.removal_reason(SimpleNamespace(rule="some_future_rule")) == "Unsolicited advertising"
    assert workflow.removal_reason(SimpleNamespace(rule="newcomer_image_post")) == "Suspected spam: first message was only an image"
