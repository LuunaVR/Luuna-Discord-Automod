import pytest

from automod import db
from automod.config import GuildConfig
from automod.health import (
    DEGRADED, HEALTHY, UNHEALTHY, ChannelAccess, GuildSnapshot, HealthStore, panel_summary, run_checks,
)

G1, G2 = 100000000000000001, 100000000000000002
T = 1_800_000_000
CFG = GuildConfig(log_channel_id=1, moderator_role_id=2)
GOOD_PERMS = frozenset({"manage_messages", "moderate_members", "ban_members", "kick_members", "view_audit_log"})


def good(**kw):
    base = dict(
        bot_permissions=GOOD_PERMS,
        channels=(ChannelAccess(10, True, True, True), ChannelAccess(11, True, True, True)),
    )
    base.update(kw)
    return GuildSnapshot(**base)


def store():
    conn = db.connect(":memory:")
    db.migrate(conn)
    return HealthStore(conn)


def test_fully_configured_server_is_healthy():
    report = run_checks(good(), CFG)
    assert report.status == HEALTHY and not report.failed
    assert panel_summary(report) == panel_summary(report).__class__("Healthy", "Good", "Good", "Connected")


@pytest.mark.parametrize(
    ("snapshot", "failed_id"),
    [
        (dict(connected=False), "discord"), (dict(intents_ok=False), "intents"), (dict(log_channel_exists=False), "log_exists"),
        (dict(log_can_send=False), "log_access"), (dict(log_can_view=False), "log_access"),
        (dict(log_can_read_history=False), "log_access"),
        (dict(bot_permissions=GOOD_PERMS - {"manage_messages"}), "manage_messages"),
        (dict(moderator_role_exists=False), "moderator_role"),
        (dict(channels=(ChannelAccess(10, False, False, False),)), "monitored"),
    ],
)
def test_critical_failures_make_the_server_unhealthy(snapshot, failed_id):
    report = run_checks(good(**snapshot), CFG)
    assert report.status == UNHEALTHY
    assert failed_id in {c.id for c in report.failed_critical}


@pytest.mark.parametrize(
    ("snapshot", "failed_id"),
    [
        (dict(bot_permissions=GOOD_PERMS - {"ban_members"}), "ban"),
        (dict(bot_permissions=GOOD_PERMS - {"kick_members"}), "kick"),
        (dict(bot_permissions=GOOD_PERMS - {"moderate_members"}), "timeout"),
        (dict(bot_permissions=GOOD_PERMS - {"view_audit_log"}), "audit_log"),
        (dict(moderator_role_pingable=False), "moderator_ping"),
        (dict(channels=(ChannelAccess(10, True, True, True), ChannelAccess(11, False, False, False))), "channel_coverage"),
        (dict(channels=(ChannelAccess(10, True, True, True), ChannelAccess(11, True, True, False))), "delete_coverage"),
    ],
)
def test_non_critical_gaps_degrade_without_stopping_the_server(snapshot, failed_id):
    report = run_checks(good(**snapshot), CFG)
    assert report.status == DEGRADED
    assert failed_id in {c.id for c in report.failed} and not report.failed_critical


def test_administrator_satisfies_permission_checks_but_is_not_required():
    admin_only = run_checks(good(bot_permissions=frozenset({"administrator"})), CFG)
    assert admin_only.status == HEALTHY
    assert run_checks(good(), CFG).status == HEALTHY  # the normal setup needs no Administrator


def test_a_mute_needs_no_role_so_only_logs_and_moderator_role_are_required():
    assert GuildConfig().missing_required() == ["Moderation Logs Channel", "Moderator Role"]
    assert not GuildConfig(log_channel_id=1, moderator_role_id=2).missing_required()
    assert {c.id for c in run_checks(good(), CFG).checks}.isdisjoint({"hierarchy", "mute_role", "mute_effective", "manage_roles"})


def test_missing_configuration_and_database_problems_are_critical_and_summarized():
    report = run_checks(good(), GuildConfig(), database_ok=False, schema_ok=False)
    assert report.status == UNHEALTHY
    assert "Moderation Logs Channel" in next(c for c in report.checks if c.id == "config").detail
    summary = panel_summary(report)
    assert (summary.status, summary.configuration, summary.database) == ("Unhealthy", "Incomplete", "Unavailable")


def test_panel_says_needs_attention_for_permission_problems():
    summary = panel_summary(run_checks(good(bot_permissions=GOOD_PERMS - {"ban_members"}), CFG))
    assert summary.status == "Degraded" and summary.permissions == "Needs Attention" and summary.configuration == "Good"


# Persistence, activation and notifications.
def test_new_server_stays_inactive_until_critical_checks_pass():
    health = store()
    assert not health.monitoring_active(G1) and not health.destructive_allowed(G1)
    health.save(G1, run_checks(good(connected=False), CFG), T)
    assert not health.monitoring_active(G1)  # failed critical checks, still inactive
    health.save(G1, run_checks(good(), CFG), T + 300)
    assert health.monitoring_active(G1) and health.destructive_allowed(G1)
    assert not health.monitoring_active(G2) and health.get(G2) is None  # per server


def test_critical_failure_suspends_destructive_action_but_not_monitoring():
    health = store()
    health.save(G1, run_checks(good(), CFG), T)
    health.save(G1, run_checks(good(log_can_send=False), CFG), T + 300)
    assert health.monitoring_active(G1) and not health.destructive_allowed(G1)
    health.save(G1, run_checks(good(), CFG), T + 600)
    assert health.destructive_allowed(G1)


def test_degraded_server_still_allows_automatic_action():
    health = store()
    health.save(G1, run_checks(good(bot_permissions=GOOD_PERMS - {"view_audit_log"}), CFG), T)
    assert health.get(G1).status == DEGRADED and health.destructive_allowed(G1)


def test_stored_report_roundtrips():
    health = store()
    report = run_checks(good(log_can_send=False), CFG)
    health.save(G1, report, T)
    assert health.report(G1) == report


def test_identical_failures_do_not_spam_the_owner_and_recovery_is_announced_once():
    health = store()
    bad = run_checks(good(log_can_send=False), CFG)
    health.save(G1, bad, T)
    assert health.notification_due(G1, bad, T) == "failure"
    for minutes in (5, 10, 60, 600):
        assert health.notification_due(G1, bad, T + minutes * 60) is None
    assert health.notification_due(G1, bad, T + 25 * 3600) == "failure"  # once a day at most
    worse = run_checks(good(log_can_send=False, connected=False), CFG)
    assert health.notification_due(G1, worse, T + 25 * 3600 + 5) == "failure"  # a different problem is news
    ok = run_checks(good(), CFG)
    assert health.notification_due(G1, ok, T + 26 * 3600) == "recovered"
    assert health.notification_due(G1, ok, T + 27 * 3600) is None
    assert health.notification_due(G2, ok, T) is None  # nothing to announce for a healthy new server


def test_degraded_only_reports_never_notify_the_owner_as_failures():
    health = store()
    degraded = run_checks(good(bot_permissions=GOOD_PERMS - {"view_audit_log"}), CFG)
    health.save(G1, degraded, T)
    assert health.notification_due(G1, degraded, T) is None
