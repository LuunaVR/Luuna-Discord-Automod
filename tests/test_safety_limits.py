import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
from fakes import FAILED, Clock, FakeGateway

from automod import db, notices
from automod.bot import AutoModClient, REFUSED
from automod.config import AppSettings, GuildConfig
from automod.exemptions import AuthorView
from automod.guard import GuardedGateway
from automod.models import Action, CaseStatus
from automod.ports import OK, Outcome, Result
from automod.ratelimit import DEFAULT_POLICIES, ActionGuard, Limit, Policy
from automod.workflow import IncomingMessage, ModerationService

G1, G2 = 100000000000000001, 100000000000000002
OWNER, BOT, MODERATOR, SPAMMER = 500000000000000001, 500000000000000002, 510000000000000001, 520000000000000001
MOD_ROLE = 600000000000000001
LOGS, GENERAL = 700000000000000001, 700000000000000003
T = 1_800_000_000
OFFER = "my commissions are open!"


def fresh(policies=None, clock=None):
    conn = db.connect(":memory:")
    db.migrate(conn)
    return ActionGuard(conn, policies, clock or Clock(T)), conn


TINY = {"x": Policy(per_guild=(Limit(3, 60),), overall=(Limit(5, 60),), per_subject=(Limit(2, 60),))}


# The limiter itself.
def test_actions_are_allowed_up_to_the_cap_then_refused_with_a_wait():
    clock = Clock(T)
    guard, _ = fresh(TINY, clock)
    assert [guard.reserve("x", G1, subject=i).allowed for i in range(3)] == [True, True, True]
    refused = guard.reserve("x", G1, subject=9)
    assert not refused.allowed and refused.reason == "limit" and refused.retry_after == 60
    clock.advance(30)
    assert guard.reserve("x", G1, subject=9).retry_after == 30
    clock.advance(31)
    assert guard.reserve("x", G1, subject=9).allowed  # the window slid, so a slot is free again


def test_an_action_nobody_wrote_a_limit_for_is_refused():
    guard, _ = fresh()
    decision = guard.reserve("something_new", G1)
    assert not decision.allowed and decision.reason == "unknown_kind"
    assert guard.status("something_new") > 10**6


def test_limits_apply_per_server_across_servers_and_per_subject():
    guard, _ = fresh(TINY)
    assert guard.reserve("x", G1, 1).allowed  # recipient 1: one of two
    assert guard.reserve("x", G1, 1).allowed  # recipient 1: two of two
    assert not guard.reserve("x", G1, 1).allowed  # the per recipient cap
    assert guard.reserve("x", G1, 2).allowed  # server one: three of three
    assert not guard.reserve("x", G1, 3).allowed  # the per server cap
    assert guard.reserve("x", G2, 7).allowed  # another server has its own allowance (overall: four of five)
    assert guard.reserve("x", G2, 8).allowed  # overall: five of five
    assert not guard.reserve("x", G2, 9).allowed  # the cap across every server


def test_limits_survive_a_restart():
    conn = db.connect(":memory:")
    db.migrate(conn)
    clock = Clock(T)
    first = ActionGuard(conn, TINY, clock)
    for i in range(3):
        first.reserve("x", G1, i)
    second = ActionGuard(conn, TINY, clock)  # the process restarted, the database did not
    assert not second.reserve("x", G1, 50).allowed


def test_a_crash_loop_cannot_reset_the_counters(tmp_path):
    clock = Clock(T)
    allowed = 0
    for _ in range(10):  # ten "restarts", each with a brand new connection and guard
        conn = db.connect(tmp_path / "loop.db")
        db.migrate(conn)
        guard = ActionGuard(conn, {"x": Policy(per_guild=(Limit(4, 600),))}, clock)
        allowed += sum(guard.reserve("x", G1).allowed for _ in range(3))
        conn.close()
    assert allowed == 4


def test_the_cap_holds_under_concurrent_callers(tmp_path):
    """Check and record are one transaction, so racing callers on separate connections cannot exceed the cap."""
    path = tmp_path / "race.db"
    seed = db.connect(path)
    db.migrate(seed)
    clock = Clock(T)
    results: list[bool] = []
    lock = threading.Lock()

    def worker():
        conn = db.connect(path)
        guard = ActionGuard(conn, {"x": Policy(per_guild=(Limit(7, 60),))}, clock)
        for _ in range(15):
            allowed = guard.reserve("x", G1).allowed
            with lock:
                results.append(allowed)
        conn.close()

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == 120 and sum(results) == 7


def test_status_never_uses_a_slot():
    guard, _ = fresh(TINY)
    for _ in range(50):
        assert guard.status("x", G1, 1) == 0
    assert all(guard.reserve("x", G1, i).allowed for i in range(3))
    assert guard.status("x", G1, 9) > 0


def test_repeated_refusals_escalate_once_per_burst():
    clock = Clock(T)
    guard, _ = fresh({"x": Policy(per_guild=(Limit(1, 3600),))}, clock)
    guard.reserve("x", G1)
    flags = [guard.reserve("x", G1).escalate for _ in range(6)]
    assert flags == [False, False, True, False, False, False]
    clock.advance(700)  # the burst is over
    flags = [guard.reserve("x", G1).escalate for _ in range(4)]
    assert flags == [False, False, True, False]  # a new burst escalates again


def test_old_records_are_pruned():
    clock = Clock(T)
    guard, conn = fresh(TINY, clock)
    guard.reserve("x", G1)
    clock.advance(3 * 86400)
    guard.reserve("x", G1)
    assert conn.execute("SELECT COUNT(*) AS n FROM action_log").fetchone()["n"] == 1


# Discord pushing back.
def test_rate_limit_responses_pause_the_kind_with_growing_delays():
    clock = Clock(T)
    guard, _ = fresh({"x": Policy(per_guild=(Limit(100, 60),))}, clock)
    guard.note_result("x", G1, "http_429")
    first = guard.reserve("x", G1)
    assert not first.allowed and first.reason == "backoff" and first.retry_after == 30
    clock.advance(31)
    assert guard.reserve("x", G1).allowed
    guard.note_result("x", G1, "http_429")
    assert guard.reserve("x", G1).retry_after == 60  # doubled
    for _ in range(10):
        clock.advance(61)
        guard.note_result("x", G1, "http_429")
    assert guard.reserve("x", G1).retry_after <= 900  # capped


def test_the_pause_level_resets_after_a_quiet_period_and_survives_restarts():
    clock = Clock(T)
    guard, conn = fresh({"x": Policy(per_guild=(Limit(100, 60),))}, clock)
    guard.note_result("x", G1, "http_429")
    assert not ActionGuard(conn, {"x": Policy(per_guild=(Limit(100, 60),))}, clock).reserve("x", G1).allowed
    clock.advance(5000)
    guard.note_result("x", G1, "http_429")
    assert guard.reserve("x", G1).retry_after == 30  # back to the first level


def test_repeated_permission_errors_stop_the_kind_for_a_while():
    clock = Clock(T)
    guard, _ = fresh({"x": Policy(per_guild=(Limit(100, 60),))}, clock)
    for _ in range(4):
        guard.note_result("x", G1, "forbidden")
    assert guard.reserve("x", G1).allowed  # four is not yet a pattern
    guard.note_result("x", G1, "forbidden")
    paused = guard.reserve("x", G1)
    assert not paused.allowed and paused.retry_after > 500
    assert guard.penalize("x", 5) == 5


def test_other_results_do_not_pause_anything():
    guard, _ = fresh({"x": Policy(per_guild=(Limit(100, 60),))})
    for detail in ("", "not_found", "network", "http_400", "member_gone"):
        guard.note_result("x", G1, detail)
    assert guard.reserve("x", G1).allowed


def test_the_default_limits_are_conservative_and_complete():
    for kind in ("ban", "kick"):
        policy = DEFAULT_POLICIES[kind]
        assert policy.per_guild[0].count <= 3 and policy.overall and policy.per_guild[-1].seconds >= 86400
    assert DEFAULT_POLICIES["dm"].per_subject[0].count <= 2  # one person is never messaged repeatedly
    for kind in ("delete_message", "role_change", "dm", "post", "owner_notice", "ban", "kick"):
        policy = DEFAULT_POLICIES[kind]
        assert policy.per_guild and policy.overall, kind  # every acting kind is capped per server and overall
    assert {"admin_reply", "lookup", "history", "review_submit", "interaction"} <= set(DEFAULT_POLICIES)


# The guarded gateway.
def guarded(policies=None, escalations=None):
    guard, conn = fresh(policies)
    inner = FakeGateway(OWNER, BOT)

    async def on_escalate(kind, guild_id):
        if escalations is not None:
            escalations.append((kind, guild_id))

    return GuardedGateway(inner, guard, on_escalate), inner, guard, conn


async def test_a_refused_action_never_reaches_discord():
    gateway, inner, guard, _ = guarded()
    results = [await gateway.ban(G1, 100 + i, "r") for i in range(5)]
    assert [r.outcome for r in results] == [Outcome.OK] * 3 + [Outcome.FAILED] * 2
    assert results[3].detail == "rate_limited" and inner.names("ban") == ["ban"] * 3


async def test_attempts_count_even_when_discord_refuses_them():
    gateway, inner, guard, _ = guarded()
    inner.script["kick"] += [FAILED, FAILED, FAILED]
    for i in range(3):
        assert (await gateway.kick(G1, i, "r")).detail == "forbidden"
    assert (await gateway.kick(G1, 9, "r")).detail == "rate_limited"
    assert inner.names("kick") == ["kick"] * 3  # failures used up the allowance, so errors cannot cause a flood


@pytest.mark.parametrize(
    ("kind", "call", "cap"),
    [
        ("delete_message", lambda g, i: g.delete_message(G1, GENERAL, i), 30),
        ("role_change", lambda g, i: g.timeout_member(G1, 1, "r"), 10),
        ("role_change", lambda g, i: g.clear_timeout(G1, 1, "r"), 10),
        ("owner_notice", lambda g, i: g.notify_owner(G1, "k", "t"), 3),
    ],
)
async def test_every_acting_method_is_capped(kind, call, cap):
    gateway, inner, _, _ = guarded()
    outcomes = [(await call(gateway, i)).outcome for i in range(cap + 5)]
    assert outcomes.count(Outcome.OK) == cap and outcomes.count(Outcome.FAILED) == 5


async def test_direct_messages_are_limited_per_recipient_and_overall():
    gateway, inner, _, _ = guarded()
    first = [(await gateway.send_dm(111, "hi")).ok for _ in range(4)]
    assert first == [True, True, False, False]  # two per person per hour
    assert (await gateway.send_dm(222, "hi")).ok  # someone else is unaffected
    sent = 3
    for user in range(300, 330):
        sent += (await gateway.send_dm(user, "hi")).ok
    assert sent <= 6 and len(inner.dms) == sent  # six a minute for the whole server


async def test_posts_are_limited_for_reviews_edits_and_reminders_together(tmp_path):
    gateway, inner, _, _ = guarded()
    case = SimpleNamespace(guild_id=G1, case_id=1)
    count = 0
    for i in range(30):
        (result, _id) = await gateway.post_review(case, ping=True)
        count += result.ok
        count += (await gateway.update_review(case)).ok
        count += (await gateway.post_reminder(case, 1)).ok
    assert count == 15  # one shared allowance of fifteen a minute
    assert (await gateway.post_review(case, ping=False))[1] is None


async def test_lookups_are_limited_and_fail_toward_not_acting():
    gateway, inner, _, _ = guarded()
    inner.add_member(G1, 5)
    outcomes = [(await gateway.get_member(G1, 5)).status for _ in range(100)]
    assert outcomes.count("present") == 90 and outcomes.count("unknown") == 10
    assert await gateway.is_banned(G1, 5) is None  # unknown, never "not banned"


async def test_servers_have_separate_allowances_but_share_the_global_one():
    gateway, inner, _, _ = guarded()
    for i in range(3):
        assert (await gateway.ban(G1, i, "r")).ok
    assert (await gateway.ban(G2, 50, "r")).ok and (await gateway.ban(G2, 51, "r")).ok  # server two is not affected
    assert (await gateway.ban(G2, 52, "r")).detail == "rate_limited"  # but the process wide cap of five is
    assert (await gateway.ban(G1, 53, "r")).detail == "rate_limited"


async def test_discord_rate_limit_responses_pause_further_attempts():
    gateway, inner, _, _ = guarded()
    inner.script["delete_message"].append(Result(Outcome.UNCERTAIN, "http_429"))
    assert (await gateway.delete_message(G1, GENERAL, 1)).detail == "http_429"
    assert (await gateway.delete_message(G1, GENERAL, 2)).detail == "rate_limited"
    assert inner.names("delete_message") == ["delete_message"]  # nothing further was sent while paused


async def test_escalation_fires_once_per_burst_and_a_broken_callback_cannot_break_refusals():
    seen = []
    gateway, inner, _, _ = guarded(escalations=seen)
    for i in range(8):
        await gateway.ban(G1, i, "r")
    assert seen == [("ban", G1)]

    async def broken(kind, guild_id):
        raise RuntimeError("boom")

    gateway2, _, _, _ = guarded()
    gateway2._on_escalate = broken
    for i in range(8):
        result = await gateway2.ban(G1, i, "r")
    assert result.detail == "rate_limited"


async def test_throttle_status_reports_paused_kinds_without_using_slots():
    gateway, inner, guard, _ = guarded()
    assert await gateway.throttle_status(G1) == {}
    for i in range(3):
        await gateway.ban(G1, i, "r")
    status = await gateway.throttle_status(G1)
    assert set(status) == {"ban"} and 0 < status["ban"] <= 600
    for _ in range(100):
        await gateway.throttle_status(G1)
    assert guard.status("kick", G1) == 0


def test_the_guard_has_no_catch_all_so_new_actions_cannot_slip_past_it():
    gateway, _, _, _ = guarded()
    assert not hasattr(GuardedGateway, "__getattr__")
    with pytest.raises(AttributeError):
        gateway.some_new_discord_action  # noqa: B018


# Nothing may reach Discord around the guard.
SRC = Path(__file__).resolve().parents[1] / "src" / "automod"
RAW_ACTIONS = re.compile(r"\.(add_roles|remove_roles|kick|ban|create_dm|unban|timeout|bulk_delete|purge)\(")


def test_only_the_adapter_makes_raw_discord_calls():
    offenders = []
    for path in SRC.glob("*.py"):
        if path.name in ("discord_gateway.py", "guard.py", "ports.py"):
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if RAW_ACTIONS.search(line) and "self.gateway." not in line and "self._inner." not in line:
                offenders.append(f"{path.name}:{number}")
    assert not offenders, offenders


def test_sending_and_editing_outside_the_adapter_goes_through_the_limiter():
    allowed = ("interaction.followup.send", "interaction.response.send_message", "await target.send(", "await message.edit(")
    offenders = []
    for path in SRC.glob("*.py"):
        if path.name == "discord_gateway.py":
            continue  # the adapter itself, only ever reached through the guard
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\.(send|edit|delete)\(", line) and not any(a in line for a in allowed) and "self.gateway." not in line \
                    and "self._inner." not in line and "self.cases." not in line and "self.conn." not in line \
                    and "path.unlink" not in line and "async def" not in line:
                offenders.append(f"{path.name}:{number}: {line.strip()[:60]}")
    assert not offenders, offenders


def test_the_client_builds_its_gateway_only_through_the_guard():
    text = (SRC / "bot.py").read_text(encoding="utf-8")
    assert "GuardedGateway(DiscordGateway(" in text
    assert len(re.findall(r"DiscordGateway\(", text)) == 1


# The workflow honours the limits before anything is said or done.
CFG = GuildConfig(log_channel_id=LOGS, moderator_role_id=MOD_ROLE)
AD = IncomingMessage


def service(policies=None, config=CFG):
    guard, conn = fresh(policies)
    clock = guard._clock
    inner = FakeGateway(OWNER, BOT)
    gateway = GuardedGateway(inner, guard)
    svc = ModerationService(conn, gateway, own_user_id=BOT, clock=clock)
    svc.configs.save(G1, config, T)
    now = datetime.fromtimestamp(T, tz=timezone.utc)
    svc.activity.ensure_channels(G1, [GENERAL], now)
    svc.activity.claim_next(G1)
    svc.activity.apply_page(G1, GENERAL, {}, None, True, now)
    svc.activity.finish_if_complete(G1, now)
    inner.add_member(G1, MODERATOR, roles={MOD_ROLE}, position=10, ban_members=True, kick_members=True)
    return SimpleNamespace(svc=svc, inner=inner, gateway=gateway, guard=guard, clock=clock, conn=conn)


_n = iter(range(830000000000000001, 840000000000000000))


def incoming(user, content=OFFER, **kw):
    return IncomingMessage(
        guild_id=G1, channel_id=GENERAL, message_id=next(_n), author=AuthorView(user_id=user), content=content,
        account_created_at=T - 86400, joined_at=T - 600, **kw,
    )


async def test_a_spam_wave_cannot_burst_past_the_limits_and_no_case_is_lost():
    env = service()
    for i in range(60):
        env.inner.add_member(G1, SPAMMER + i)
        await env.svc.handle_message(incoming(SPAMMER + i))
    assert len(env.inner.names("delete_message")) <= 30  # the deletion cap held
    assert len(env.inner.reviews) <= 15  # so did the cap on posts
    assert len(env.svc.cases.list_open(G1)) == 60  # but every case was kept
    assert env.svc.breaker.is_open(G1)  # and the wave tripped the circuit breaker
    assert not env.inner.names("ban", "kick")
    # Once the window has passed the missing reviews are posted, a few at a time and never as a burst.
    env.clock.advance(61)
    await env.svc.reconcile()
    posted = len(env.inner.reviews)
    assert 15 < posted <= 30
    for _ in range(6):
        env.clock.advance(61)
        await env.svc.reconcile()
    assert len(env.svc.cases.list_open(G1)) == 60
    assert all(c.review_message_id is not None for c in env.svc.cases.list_open(G1))


async def test_a_moderator_cannot_ban_past_the_limit_and_nobody_is_told_about_a_ban_that_cannot_happen():
    env = service()
    cases = []
    for i in range(4):
        env.inner.add_member(G1, SPAMMER + i)
        recorded = await env.svc.handle_message(incoming(SPAMMER + i, content="check out my new art! link in my bio"))
        cases.append(recorded.case)
    results = [await env.svc.submit_review(G1, c.case_id, MODERATOR, "BAN", None) for c in cases]
    assert [r.status for r in results] == ["resolved", "resolved", "resolved", "failed"]
    assert "ban limit" in results[3].message and "minute" in results[3].message
    assert env.inner.names("ban") == ["ban"] * 3
    assert len(env.inner.dms) == 3  # the fourth person was never told they were being banned
    assert env.svc.cases.get(G1, cases[3].case_id).status is CaseStatus.PENDING  # it stays for later
    opened = await env.svc.open_review(G1, cases[3].case_id, MODERATOR)
    assert Action.BAN not in opened.actions and Action.WARN in opened.actions  # and the option is not even offered
    env.clock.advance(601)
    assert (await env.svc.submit_review(G1, cases[3].case_id, MODERATOR, "BAN", None)).status == "resolved"


async def test_kicks_are_limited_independently_of_bans():
    env = service()
    outcomes = []
    for i in range(4):
        env.inner.add_member(G1, SPAMMER + i)
        case = (await env.svc.handle_message(incoming(SPAMMER + i, content="check out my new art! link in my bio"))).case
        outcomes.append((await env.svc.submit_review(G1, case.case_id, MODERATOR, "KICK", "r")).status)
    assert outcomes == ["resolved"] * 3 + ["failed"]
    assert env.inner.names("kick") == ["kick"] * 3


async def test_removing_a_banned_persons_messages_respects_the_limit_and_finishes_later():
    env = service()
    env.inner.add_member(G1, SPAMMER)
    case = (await env.svc.handle_message(incoming(SPAMMER, content="check out my new art! link in my bio"))).case
    for i in range(60):
        env.svc.note_message(G1, SPAMMER, GENERAL, 850000000000000000 + i)
    assert (await env.svc.submit_review(G1, case.case_id, MODERATOR, "BAN", None)).status == "resolved"
    first_pass = len(env.inner.names("delete_message"))
    assert 25 <= first_pass <= 30  # stopped at the cap instead of being refused sixty times
    events = [kind for kind, _ in env.svc.cases.events(G1, case.case_id)]
    assert "messages_removal_incomplete" in events and not env.conn.execute("SELECT 1 FROM action_denials").fetchall()
    assert not env.svc.breaker.is_open(G1)  # a big cleanup is not an incident
    env.clock.advance(61)
    summary = await env.svc.reconcile()
    assert summary["cleanups"] == 1
    env.clock.advance(61)
    await env.svc.reconcile()
    final = [kind for kind, _ in env.svc.cases.events(G1, case.case_id)]
    assert final[-1] == "messages_removal_complete"
    assert len(env.inner.names("delete_message")) == 61  # each message exactly once: the retry resumed, it did not start over
    assert env.svc.cases.incomplete_cleanups() == []


async def test_recovery_does_not_hammer_a_paused_kind():
    env = service()
    for i in range(20):
        env.inner.add_member(G1, SPAMMER + i)
        await env.svc.handle_message(incoming(SPAMMER + i, content="check out my new art! link in my bio"))
    denials_before = env.conn.execute("SELECT COUNT(*) AS n FROM action_denials").fetchone()["n"]
    for _ in range(10):
        await env.svc.reconcile()  # posting is paused, so recovery must not even try
    assert env.conn.execute("SELECT COUNT(*) AS n FROM action_denials").fetchone()["n"] == denials_before


async def test_unreachable_limits_still_leave_every_case_for_a_moderator():
    env = service({**DEFAULT_POLICIES, "post": Policy(per_guild=(Limit(1, 3600),), overall=(Limit(1, 3600),))})
    for i in range(3):
        env.inner.add_member(G1, SPAMMER + i)
        await env.svc.handle_message(incoming(SPAMMER + i, content="check out my new art! link in my bio"))
    assert len(env.svc.cases.list_open(G1)) == 3 and len(env.inner.reviews) == 1


# The bot's own sends, edits and clicks.
@pytest.fixture
def bot(tmp_path):
    conn = db.connect(":memory:")
    db.migrate(conn)
    client = AutoModClient(AppSettings(token="x" * 30, data_dir=tmp_path, maintainer_id=OWNER), conn)
    client._connection.user = SimpleNamespace(id=BOT)
    return SimpleNamespace(client=client, conn=conn, tmp=tmp_path)


async def test_the_bots_own_sends_and_edits_are_limited(bot):
    sent = []

    class Channel:
        async def send(self, **kw):
            sent.append(kw)
            return object()

    results = [await bot.client._send(Channel(), "admin_reply", subject=77, view=None) for _ in range(9)]
    assert results.count(REFUSED) == 3 and len(sent) == 6  # six replies per person per ten minutes
    edited = []

    class Message:
        async def edit(self, **kw):
            edited.append(kw)

    outcomes = [await bot.client._edit(Message(), view=None) for _ in range(20)]
    assert outcomes.count(REFUSED) == 5 and len(edited) == 15


async def test_a_send_that_returns_nothing_is_not_mistaken_for_a_refusal(bot):
    class Quiet:
        async def send(self, **kw):
            return None

    assert await bot.client._send(Quiet(), "dm", subject=5) is None and REFUSED is not None


async def test_escalation_pauses_automatic_action_tells_the_owner_and_queues_a_maintainer_notice(bot):
    notified = []

    async def notify(guild_id, kind, text):
        notified.append((guild_id, kind))
        return OK

    bot.client.gateway.notify_owner = notify
    bot.client.service.configs.save(G1, CFG, T)
    await bot.client._on_rate_escalation("delete_message", G1)
    await bot.client._on_rate_escalation("delete_message", G1)  # a second escalation changes nothing more
    assert bot.client.service.breaker.is_open(G1) and "delete message" in bot.client.service.breaker.state(G1).reason
    assert notified == [(G1, "rate_limit")]
    queued = notices.pending_notifications(bot.tmp / "notifications")
    assert len(queued) == 2 and "Action Limit Reached" in queued[0][1] and "Message Deletion" in queued[0][1]


async def test_escalating_bans_notifies_without_pausing_the_whole_server(bot):
    bot.client.service.configs.save(G1, CFG, T)
    await bot.client._on_rate_escalation("ban", G1)
    assert not bot.client.service.breaker.is_open(G1)
    assert notices.pending_notifications(bot.tmp / "notifications")


def click(user, custom_id="luuna-automod:v1:details:100000000000000001:1"):
    calls = []

    class Response:
        def is_done(self):
            return bool(calls)

        async def send_message(self, *a, **kw):
            calls.append(kw)

    return SimpleNamespace(type=discord.InteractionType.component, data={"custom_id": custom_id}, response=Response(),
                           followup=Response(), guild_id=G1, user=SimpleNamespace(id=user), message=None), calls


async def test_someone_clicking_faster_than_a_person_can_is_ignored(bot):
    answered = 0
    for _ in range(40):
        event, calls = click(MODERATOR)
        await bot.client.on_interaction(event)
        answered += bool(calls)
    assert 0 < answered <= 20  # the rest produce no work and no output
    other, calls = click(MODERATOR + 1)
    await bot.client.on_interaction(other)
    assert calls  # a different person is unaffected


async def test_foreign_controls_never_use_the_allowance(bot):
    for _ in range(200):
        event, calls = click(MODERATOR, custom_id="some-other-bot:button")
        await bot.client.on_interaction(event)
        assert not calls
    assert bot.client.limiter.status("interaction", G1, MODERATOR) == 0


def test_the_new_notice_renders_safely():
    text = notices.render_notification({"kind": "rate_limit", "action": "<@1> ban", "refused": "<script>"})
    assert "<@1>" not in text and "**Action:** Action" in text and "**Times Refused:** 0" in text
    assert "Ban" in notices.render_notification({"kind": "rate_limit", "action": "ban", "refused": 3})


# The emergency stop.
async def test_the_emergency_stop_refuses_everything_that_acts_and_survives_a_restart():
    gateway, inner, guard, conn = guarded()
    guard.set_paused(True)
    outcomes = [
        await gateway.ban(G1, 1, "r"), await gateway.kick(G1, 1, "r"), await gateway.delete_message(G1, GENERAL, 1),
        await gateway.timeout_member(G1, 1, "r"), await gateway.clear_timeout(G1, 1, "r"),
        await gateway.send_dm(111, "hi"), await gateway.notify_owner(G1, "k", "t"),
    ]
    assert all(r.outcome is Outcome.FAILED and r.detail == "rate_limited" for r in outcomes)
    assert not inner.calls  # nothing reached Discord
    assert set(await gateway.throttle_status(G1)) >= {"ban", "kick", "delete_message"}
    assert guard.reserve("interaction", G1, 5).allowed and guard.reserve("lookup", G1).allowed  # the console keeps working
    assert guard.reserve("admin_reply", 0, 5).allowed
    assert ActionGuard(conn, clock=guard._clock).is_paused()  # a restart does not clear it
    guard.set_paused(False)
    assert (await gateway.ban(G1, 2, "r")).outcome is Outcome.OK


def test_a_stop_never_counts_as_a_refusal_so_it_cannot_escalate():
    guard, _ = fresh()
    guard.set_paused(True)
    for i in range(20):
        decision = guard.reserve("ban", G1, i)
        assert not decision.allowed and not decision.escalate
    guard.set_paused(False)
    assert guard.reserve("ban", G1, 99).allowed  # and nothing was used up while it was stopped


async def test_while_stopped_nothing_is_judged_recorded_or_posted():
    env = service()
    env.guard.set_paused(True)
    env.svc._stopped = env.guard.is_paused
    env.inner.add_member(G1, SPAMMER)
    assert await env.svc.handle_message(incoming(SPAMMER)) is None
    assert not env.svc.cases.list_open(G1) and not env.inner.calls
    env.guard.set_paused(False)
    assert (await env.svc.handle_message(incoming(SPAMMER))) is not None  # and it picks up again afterwards
