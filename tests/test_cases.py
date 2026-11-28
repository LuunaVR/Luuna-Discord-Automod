import sqlite3

import pytest

from automod import db
from automod.cases import CaseStore
from automod.detection import MessageContext, evaluate
from automod.models import Action, CaseStatus, OpState, RestrictionState

G1, G2 = 100000000000000001, 100000000000000002
USER, OTHER_USER = 200000000000000001, 200000000000000002
CHAN = 300000000000000001
T = 1_800_000_000

AD = "commissions are open! dm me to book your slot, special discount, prices start at $20"
DETECTION = evaluate(MessageContext(content=AD, account_age_days=2, joined_age_hours=1, prior_message_count=0))


@pytest.fixture
def store():
    conn = db.connect(":memory:")
    db.migrate(conn)
    return CaseStore(conn)


def record(store, *, guild=G1, user=USER, message=400000000000000001, content=AD, now=T, channel=CHAN):
    return store.record_detection(
        guild_id=guild, user_id=user, channel_id=channel, message_id=message, detection=DETECTION,
        content=content, attachments=[{"name": "a.png", "size": 10}], account_created_at=T - 86400,
        joined_at=T - 600, known_message_count=0, now=now,
    )


def test_detection_creates_a_pending_case_with_everything_preserved(store):
    assert DETECTION is not None
    result = record(store)
    case = result.case
    assert result.outcome == "created" and case.case_id == 1 and case.status is CaseStatus.PENDING
    assert case.original_content == AD
    assert case.attachments == [{"name": "a.png", "size": 10}]
    assert case.detection == DETECTION.to_dict()
    assert case.rules_version == DETECTION.rules_version
    assert case.suggested_action is Action.BAN and case.known_message_count == 0
    assert [e.content for e in store.evidence(G1, 1)] == [AD]


def test_duplicate_gateway_event_does_not_create_or_change_anything(store):
    first = record(store)
    again = record(store)
    assert again.outcome == "duplicate" and again.case.case_id == first.case.case_id
    assert len(store.list_open(G1)) == 1 and len(store.evidence(G1, 1)) == 1


def test_edited_message_attaches_new_evidence_and_keeps_the_original(store):
    record(store)
    edited = record(store, content=AD + " (edited)")
    assert edited.outcome == "attached" and edited.case.case_id == 1
    assert [e.content for e in store.evidence(G1, 1)] == [AD, AD + " (edited)"]
    assert edited.case.original_content == AD
    assert ("edited", {"message_id": 400000000000000001}) in store.events(G1, 1)


def test_second_message_from_same_user_attaches_to_the_open_case(store):
    record(store)
    more = record(store, message=400000000000000002)
    assert more.outcome == "attached" and more.case.case_id == 1
    assert len(store.list_open(G1)) == 1 and len(store.evidence(G1, 1)) == 2


def test_resolved_case_does_not_block_a_new_one(store):
    record(store)
    assert store.claim_resolution(G1, 1, 9, Action.NO_ACTION, None, T)
    assert store.finalize_resolution(G1, 1, action_taken=Action.NO_ACTION, method="Moderation Review",
                                     resolved_by=9, reason=None, notification=None, now=T)
    again = record(store, message=400000000000000003)
    assert again.outcome == "created" and again.case.case_id == 2


def test_case_numbers_and_data_are_isolated_per_guild(store):
    a = record(store, guild=G1)
    b = record(store, guild=G2)
    assert a.case.case_id == 1 and b.case.case_id == 1
    assert store.get(G1, 1).guild_id == G1 and store.get(G2, 1).guild_id == G2
    assert store.get(G2, 2) is None
    assert len(store.list_open(G1)) == 1 and store.stats(G2).pending == 1
    store.add_event(G1, 1, "note", {}, T)
    assert all(kind != "note" for kind, _ in store.events(G2, 1))
    assert store.open_case_for_user(G2, USER).guild_id == G2


def test_only_one_concurrent_resolution_wins(store):
    record(store)
    assert store.claim_resolution(G1, 1, 10, Action.BAN, None, T) is True
    assert store.claim_resolution(G1, 1, 11, Action.WARN, "x", T) is False
    claimed = store.get(G1, 1)
    assert claimed.status is CaseStatus.RESOLVING and claimed.claimed_by == 10 and claimed.claimed_action is Action.BAN
    # A claim for the wrong guild cannot touch the case.
    assert store.claim_resolution(G2, 1, 12, Action.BAN, None, T) is False


def test_resolution_lifecycle_and_stats(store):
    record(store)
    assert store.claim_resolution(G1, 1, 10, Action.FALSE_POSITIVE, "not an ad", T)
    assert store.finalize_resolution(G1, 1, action_taken=Action.FALSE_POSITIVE, method="Moderation Review",
                                     resolved_by=10, reason="not an ad", notification={"state": "delivered"}, now=T + 5)
    done = store.get(G1, 1)
    assert done.status is CaseStatus.RESOLVED and done.action_taken is Action.FALSE_POSITIVE
    assert done.resolved_by == 10 and done.moderator_reason == "not an ad" and done.resolved_at == T + 5
    assert done.notification == {"state": "delivered"}
    assert done.suggested_action is Action.BAN  # the recommendation is preserved next to the actual action
    stats = store.stats(G1)
    assert (stats.pending, stats.resolved, stats.false_positives) == (0, 1, 1)
    # Finalizing twice or aborting a finished case does nothing.
    assert not store.finalize_resolution(G1, 1, action_taken=Action.BAN, method="x", resolved_by=1, reason=None,
                                         notification=None, now=T)
    assert not store.abort_resolution(G1, 1)


def test_abort_returns_case_to_pending_for_another_attempt(store):
    record(store)
    assert store.claim_resolution(G1, 1, 10, Action.BAN, None, T)
    assert store.abort_resolution(G1, 1)
    back = store.get(G1, 1)
    assert back.status is CaseStatus.PENDING and back.claimed_by is None and back.claimed_action is None
    assert store.claim_resolution(G1, 1, 11, Action.KICK, None, T)


def test_external_resolution_only_applies_to_pending_cases(store):
    record(store)
    assert store.resolve_external(G1, 1, action_taken=Action.BAN, resolved_by=None, reason="audit reason",
                                  method="External Moderation Action", now=T)
    done = store.get(G1, 1)
    assert done.status is CaseStatus.RESOLVED and done.resolved_by is None and done.moderator_reason == "audit reason"
    assert not store.resolve_external(G1, 1, action_taken=Action.KICK, resolved_by=5, reason=None, method="x", now=T)

    record(store, message=400000000000000009)
    assert store.claim_resolution(G1, 2, 10, Action.WARN, None, T)  # review already in flight
    assert not store.resolve_external(G1, 2, action_taken=Action.BAN, resolved_by=5, reason=None, method="x", now=T)


def test_stalled_resolutions_are_found_for_recovery(store):
    record(store)
    store.claim_resolution(G1, 1, 10, Action.BAN, None, T)
    assert store.stalled_resolutions(older_than=T - 1) == []
    assert [c.case_id for c in store.stalled_resolutions(older_than=T + 60)] == [1]


def test_restriction_ownership_tracking(store):
    record(store)
    assert store.restriction(G1, 1) is None
    store.set_restriction(G1, 1, 777, RestrictionState.APPLIED, T)
    assert store.restriction(G1, 1) == (777, RestrictionState.APPLIED)
    assert store.users_with_applied_restriction(G1, USER) == [(1, 777)]
    assert store.users_with_applied_restriction(G2, USER) == []
    store.set_restriction(G1, 1, 777, RestrictionState.PREEXISTING, T)
    assert store.users_with_applied_restriction(G1, USER) == []  # not ours, never reapplied or removed
    store.set_restriction(G1, 1, 777, RestrictionState.REMOVED, T)
    assert store.restriction(G1, 1)[1] is RestrictionState.REMOVED


def test_operation_journal_tracks_uncertain_outcomes(store):
    record(store)
    delete_op = store.begin_op(G1, 1, "delete_message", "msg", T)
    mute_op = store.begin_op(G1, 1, "add_mute", "role", T)
    assert [k for _, k, _ in store.open_ops(G1, 1)] == ["delete_message", "add_mute"]
    store.finish_op(delete_op, OpState.SUCCEEDED, "ok", T)
    store.finish_op(mute_op, OpState.UNCERTAIN, "timeout", T)
    assert store.open_ops(G1, 1) == [(mute_op, "add_mute", OpState.UNCERTAIN)]
    assert store.ops(G1, 1) == [("delete_message", OpState.SUCCEEDED), ("add_mute", OpState.UNCERTAIN)]


def test_reminders_are_sent_once_and_never_for_resolved_cases(store):
    record(store)
    store.schedule_reminders(G1, 1, T, [3600, 86400])
    store.schedule_reminders(G1, 1, T, [3600, 86400])  # scheduling twice does not duplicate
    assert store.due_reminders(T + 3599) == []
    assert store.due_reminders(T + 3600) == [(G1, 1, 1)]
    assert store.claim_reminder(G1, 1, 1, T + 3600) is True
    assert store.claim_reminder(G1, 1, 1, T + 3601) is False  # a restart cannot send it again
    assert store.due_reminders(T + 3700) == []
    assert store.due_reminders(T + 86400) == [(G1, 1, 2)]
    store.claim_resolution(G1, 1, 10, Action.WARN, None, T)
    store.finalize_resolution(G1, 1, action_taken=Action.WARN, method="m", resolved_by=10, reason="r",
                              notification=None, now=T + 90000)
    assert store.due_reminders(T + 10**6) == []


def test_malicious_content_is_stored_verbatim_and_database_stays_intact(store):
    nasty = "'); DROP TABLE cases; -- \x00 </script> ${jndi:ldap://x} ../../etc/passwd ‮ @everyone ```"
    result = record(store, content=nasty)
    assert result.case.original_content == nasty
    assert store.stats(G1).pending == 1
    record(store, guild=G1, user=OTHER_USER, message=400000000000000050, content="x' OR '1'='1")
    assert len(store.list_open(G1)) == 2


def test_database_constraints_backstop_the_one_open_case_rule(store):
    record(store)
    with pytest.raises(sqlite3.IntegrityError):
        store._conn.execute(
            "INSERT INTO cases (guild_id, case_id, user_id, channel_id, message_id, status, category, rule, "
            "rules_version, detection_json, suggested_action, original_content, detected_at) "
            "VALUES (?, 99, ?, 1, 99, 'pending', 'c', 'r', '1', '{}', 'BAN', 'x', 1)",
            (G1, USER),
        )
