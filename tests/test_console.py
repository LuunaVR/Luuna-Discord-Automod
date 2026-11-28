import json
import time
from types import SimpleNamespace

import pytest
from fakes import Clock

from automod import db, detection
from automod.breaker import CircuitBreaker
from automod.config import ConfigStore, GuildConfig
from automod.console import CATEGORY_LABELS, KIND_LABELS, Console
from automod.detection import MessageContext, evaluate
from automod.health import HealthStore
from automod.ratelimit import ActionGuard

G1 = 100000000000000001
ACTOR = 510000000000000001
T = 1_800_000_000
NEW = dict(account_age_days=2, joined_age_hours=1, prior_message_count=0)


@pytest.fixture(autouse=True)
def clean_engine():
    detection.set_custom_phrases({})
    yield
    detection.set_custom_phrases({})


@pytest.fixture
def env(tmp_path):
    conn = db.connect(":memory:")
    db.migrate(conn)
    clock = Clock(T)
    guard = ActionGuard(conn, clock=clock)
    breaker = CircuitBreaker(conn)
    data = tmp_path / "data"
    data.mkdir()
    console = Console(conn, guard, breaker, data_dir=data, version="9.9.9", clock=clock)
    return SimpleNamespace(conn=conn, clock=clock, guard=guard, breaker=breaker, console=console, data=data)


def drain(guard, kind, guild=G1, tries=100):
    return sum(guard.reserve(kind, guild, 1000 + i).allowed for i in range(tries))


# Editing limits.
def test_an_edited_limit_applies_immediately_and_survives_a_restart(env):
    assert env.console.save_limits(ACTOR, "ban", ["5", "10", "5", "15"]).ok
    assert drain(env.guard, "ban") == 5  # was 3
    restarted = ActionGuard(env.conn, clock=env.clock)
    assert [r.count for r in restarted.rows("ban")] == [5, 10, 5, 15]


def test_a_limit_can_never_exceed_its_ceiling(env):
    ceiling = env.guard.rows("ban")[0].ceiling
    assert ceiling == 3 * 4
    assert env.console.save_limits(ACTOR, "ban", [str(ceiling), "10", "5", "15"]).ok
    refused = env.console.save_limits(ACTOR, "ban", [str(ceiling + 1), "10", "5", "15"])
    assert not refused.ok and str(ceiling) in refused.message
    assert env.guard.rows("ban")[0].count == ceiling  # the failed edit changed nothing


def test_nothing_is_saved_unless_every_value_is_valid(env):
    for bad in (["x", "10", "5", "15"], ["-1", "10", "5", "15"], ["3.5", "10", "5", "15"], ["3", "10", "5"], ["3", "10", "5", "15", "9"],
                ["", "10", "5", "15"], ["99999999", "10", "5", "15"]):
        assert not env.console.save_limits(ACTOR, "ban", bad).ok, bad
    assert [r.count for r in env.guard.rows("ban")] == [3, 10, 5, 15]
    assert env.conn.execute("SELECT COUNT(*) AS n FROM limit_overrides").fetchone()["n"] == 0


def test_a_limit_of_zero_switches_the_action_off(env):
    assert env.console.save_limits(ACTOR, "delete_message", ["0", "200", "60", "400"]).ok
    decision = env.guard.reserve("delete_message", G1)
    assert not decision.allowed and decision.retry_after >= 60
    assert drain(env.guard, "delete_message") == 0
    assert env.console.save_limits(ACTOR, "delete_message", ["30", "200", "60", "400"]).ok  # and back on
    assert drain(env.guard, "delete_message") > 0


def test_other_actions_are_untouched_by_an_edit(env):
    env.console.save_limits(ACTOR, "kick", ["1", "10", "5", "15"])
    assert [r.count for r in env.guard.rows("ban")] == [3, 10, 5, 15]
    assert drain(env.guard, "ban") == 3


def test_reset_returns_to_the_defaults_and_removes_the_override(env):
    env.console.save_limits(ACTOR, "ban", ["1", "2", "3", "4"])
    assert env.console.reset_limits(ACTOR, "ban").ok
    assert [r.count for r in env.guard.rows("ban")] == [3, 10, 5, 15]
    assert env.conn.execute("SELECT COUNT(*) AS n FROM limit_overrides").fetchone()["n"] == 0


def test_saving_the_defaults_leaves_no_override_behind(env):
    env.console.save_limits(ACTOR, "ban", ["4", "10", "5", "15"])
    env.console.save_limits(ACTOR, "ban", ["3", "10", "5", "15"])
    assert env.conn.execute("SELECT COUNT(*) AS n FROM limit_overrides").fetchone()["n"] == 0


def test_unknown_actions_cannot_be_edited(env):
    assert not env.console.save_limits(ACTOR, "format_disk", ["1"]).ok
    assert not env.console.reset_limits(ACTOR, "nope").ok
    with pytest.raises(ValueError):
        env.guard.set_limits("nope", [1])


def test_every_limited_action_is_editable_and_labelled(env):
    kinds = env.console.limit_kinds()
    assert set(kinds) == set(KIND_LABELS)
    for kind in kinds:
        lines = env.console.limit_lines(kind)
        assert lines and all(line.low <= line.count <= line.high and line.label for line in lines)
        assert len(lines) <= 5  # a form holds five fields


def test_the_flag_breaker_can_be_made_less_sensitive_within_bounds(env):
    assert [line.count for line in env.console.limit_lines("breaker")] == [3, 5, 10]
    assert env.console.save_limits(ACTOR, "breaker", ["20", "30", "50"]).ok
    for user in range(19):
        assert not env.breaker.record_flag(G1, user, T).is_open  # was 3
    assert env.breaker.record_flag(G1, 99, T).is_open
    for bad in (["0", "5", "10"], ["101", "5", "10"], ["3", "5"]):
        assert not env.console.save_limits(ACTOR, "breaker", bad).ok
    assert CircuitBreaker(env.conn).thresholds()[0][0] == 20  # persisted
    assert env.console.reset_limits(ACTOR, "breaker").ok and env.breaker.thresholds()[0][0] == 3


def test_an_explicit_breaker_configuration_is_not_overridden_by_the_database(env):
    env.console.save_limits(ACTOR, "breaker", ["20", "30", "50"])
    explicit = CircuitBreaker(env.conn, ((2, 60),))
    assert explicit.thresholds() == ((2, 60),)


def test_limit_changes_are_audited_only_when_something_changed(env):
    env.console.save_limits(ACTOR, "ban", ["3", "10", "5", "15"])  # the same as now
    assert env.console.audit() == []
    env.console.save_limits(ACTOR, "ban", ["5", "10", "5", "15"])
    env.console.reset_limits(ACTOR, "ban")
    entries = env.console.audit()
    assert [e.area for e in entries] == ["Limits", "Limits"] and entries[0].summary == "Ban: reset to defaults"
    assert "[3, 10, 5, 15] to [5, 10, 5, 15]" in entries[1].summary and entries[0].actor_id == ACTOR


# Phrases.
def test_a_custom_offer_phrase_is_applied_to_detection_immediately(env):
    message = "hit me up, i do portraits for cash"
    assert evaluate(MessageContext(content=message, **NEW)) is None
    assert env.console.save_phrases(ACTOR, "offer", "I do portraits for cash\nportraits for cash").ok  # duplicates collapse
    result = evaluate(MessageContext(content=message, **NEW))
    assert result is not None and "portraits for cash" in result.matched_phrases
    assert env.console.phrases("offer") == ["i do portraits for cash", "portraits for cash"]


def test_removing_a_phrase_takes_effect_at_once(env):
    env.console.save_phrases(ACTOR, "offer", "portraits for cash")
    assert evaluate(MessageContext(content="portraits for cash", **NEW)) is not None
    env.console.save_phrases(ACTOR, "offer", "")
    assert evaluate(MessageContext(content="portraits for cash", **NEW)) is None
    assert env.console.phrases("offer") == []


def test_an_allow_phrase_stops_a_false_positive(env):
    ad = "commissions are open! dm me to book your slot, special discount"
    assert evaluate(MessageContext(content=ad, **NEW)) is not None
    env.console.save_phrases(ACTOR, "allow", "book your slot")
    assert evaluate(MessageContext(content=ad, **NEW)) is None
    assert evaluate(MessageContext(content="commissions are open! dm me", **NEW)) is not None  # other wording still judged


def test_phrases_are_matched_as_whole_words_and_ignore_case_and_styling(env):
    env.console.save_phrases(ACTOR, "offer", "cheap portraits")
    assert evaluate(MessageContext(content="CHEAP PORTRAITS available", **NEW)) is not None
    assert evaluate(MessageContext(content="\U0001d402\U0001d407\U0001d404\U0001d400\U0001d40f portraits", **NEW)) is not None
    assert evaluate(MessageContext(content="uncheap portraitsss", **NEW)) is None


def test_phrases_are_literal_text_never_patterns(env):
    assert env.console.save_phrases(ACTOR, "offer", "a+b(c d\nx.*y z\n[unclosed word\n(?P<x>y) z").ok
    # None of these would match if the phrases were treated as patterns, and none of them contains the literal text.
    for content in ("aab c d", "x anything y z", "unclosed word", "y z", "aaab(c d"):
        assert evaluate(MessageContext(content=content, **NEW)) is None, content
    assert evaluate(MessageContext(content="here: x.*y z", **NEW)) is not None  # the literal text does match


def test_invalid_phrases_are_reported_by_line_and_nothing_is_saved(env):
    result = env.console.save_phrases(ACTOR, "offer", "good phrase\nx\n!!!\n" + "word " * 10)
    assert not result.ok and "Line 2" in result.message and "Line 3" in result.message and "Line 4" in result.message
    assert env.console.phrases("offer") == []
    env.console.save_phrases(ACTOR, "offer", "good phrase")
    assert not env.console.save_phrases(ACTOR, "offer", "good phrase\nx").ok
    assert env.console.phrases("offer") == ["good phrase"]  # the old set stays when the new one is invalid


def test_phrase_limits(env):
    many = "\n".join(f"phrase number {i}" for i in range(101))
    assert not env.console.save_phrases(ACTOR, "offer", many).ok
    assert env.console.save_phrases(ACTOR, "offer", "\n".join(f"phrase number {i}" for i in range(100))).ok
    assert not env.console.save_phrases(ACTOR, "offer", "x" * 5000).ok
    assert not env.console.save_phrases(ACTOR, "not_a_category", "hello there").ok
    with pytest.raises(ValueError):
        env.console.phrases("not_a_category")


def test_every_category_is_labelled_and_editable(env):
    assert set(CATEGORY_LABELS) == set(detection.CUSTOM_CATEGORIES)
    for category in detection.CUSTOM_CATEGORIES:
        assert env.console.save_phrases(ACTOR, category, "some words here").ok


def test_phrases_survive_a_restart(env):
    env.console.save_phrases(ACTOR, "offer", "portraits for cash")
    detection.set_custom_phrases({})  # a fresh process starts with nothing loaded
    assert evaluate(MessageContext(content="portraits for cash", **NEW)) is None
    env.console.load_phrases()
    assert evaluate(MessageContext(content="portraits for cash", **NEW)) is not None


def test_a_hundred_phrases_in_every_category_cannot_slow_detection_down(env):
    for category in detection.CUSTOM_CATEGORIES:
        env.console.save_phrases(ACTOR, category, "\n".join(f"{category} phrase {i} here" for i in range(100)))
    start = time.perf_counter()
    for content in ("a " * 4000, "commissions open " * 400, "x" * 8000):
        evaluate(MessageContext(content=content, **NEW))
    assert time.perf_counter() - start < 3


def test_phrase_changes_are_audited(env):
    env.console.save_phrases(ACTOR, "offer", "alpha beta\ngamma delta")
    env.console.save_phrases(ACTOR, "offer", "alpha beta\nepsilon zeta")
    summaries = [e.summary for e in env.console.audit()]
    assert summaries[1] == "Commission Offers: 2 added, 0 removed" and summaries[0] == "Commission Offers: 1 added, 1 removed"


def test_custom_phrases_never_leave_the_engine_in_a_half_applied_state():
    with pytest.raises(ValueError):
        detection.set_custom_phrases({"offer": ["fine phrase"], "bogus": ["x y"]})
    assert detection.custom_phrase_count() == {}


# Logs.
def write_log(env, lines, name="automod.log"):
    folder = env.data / "logs"
    folder.mkdir(exist_ok=True)
    (folder / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


def line(n, level="INFO", text="something happened"):
    return f"2026-11-25 12:00:{n:02d},000 {level} automod.test {text} {n}"


def test_logs_are_shown_newest_first_and_paged(env):
    write_log(env, [line(i) for i in range(25)])
    first = env.console.read_log("all", 0)
    assert len(first.lines) == 10 and first.lines[0].endswith(" 24") and first.has_older and not first.has_newer
    third = env.console.read_log("all", 2)
    assert len(third.lines) == 5 and third.lines[-1].endswith(" 0") and not third.has_older and third.has_newer
    assert env.console.read_log("all", 99).lines == []


def test_logs_can_be_filtered_by_level(env):
    write_log(env, [line(1), line(2, "WARNING"), line(3), line(4, "ERROR"), line(5, "CRITICAL"), line(6)])
    assert len(env.console.read_log("all").lines) == 6
    warnings = env.console.read_log("warnings").lines
    assert [l.split()[2] for l in warnings] == ["CRITICAL", "ERROR", "WARNING"]
    assert [l.split()[2] for l in env.console.read_log("errors").lines] == ["CRITICAL", "ERROR"]
    assert env.console.read_log("nonsense").lines  # an unknown filter shows everything


def test_long_lines_are_shortened_with_only_an_ellipsis(env):
    write_log(env, [line(1, text="x" * 500)])
    shown = env.console.read_log().lines[0]
    assert shown.endswith("…") and len(shown) <= 151 and "..." not in shown


def test_missing_or_unreadable_logs_are_an_empty_page_not_an_error(env):
    assert env.console.read_log().lines == []
    (env.data / "logs").mkdir()
    (env.data / "logs" / "automod.log").write_bytes(b"\xff\xfe\x00 not text \xff\n")
    assert isinstance(env.console.read_log().lines, list)


def test_older_rotated_logs_fill_the_view_and_huge_logs_are_only_tailed(env):
    write_log(env, [line(i) for i in range(3)], "automod.log.1")
    write_log(env, [line(10 + i) for i in range(3)])
    shown = env.console.read_log().lines
    assert len(shown) == 6 and shown[0].endswith(" 12") and shown[-1].endswith(" 0")
    write_log(env, ["2026-11-25 12:00:00,000 INFO automod.test " + "y" * 200] * 20000)  # about 4 MB
    assert len(env.console.read_log().lines) == 10  # and it returned quickly without reading all of it


# Status.
def test_status_reports_the_running_state(env):
    configs, health = ConfigStore(env.conn), HealthStore(env.conn)
    configs.save(G1, GuildConfig(log_channel_id=1, moderator_role_id=2), T)
    env.clock.advance(3600)
    (env.data / "backups").mkdir()
    (env.data / "backups" / "automod-20261125-000000.db").write_text("x")
    (env.data / "notifications").mkdir()
    (env.data / "notifications" / "a.json").write_text("{}")
    write_log(env, [line(1)])
    for i in range(3):
        env.guard.reserve("ban", G1, i)
    status = env.console.status(health, configs)
    assert status.version == "9.9.9" and status.schema == db.LATEST_VERSION and status.uptime_seconds == 3600
    assert (status.configured_servers, status.active_servers, status.breaker_open) == (1, 0, 0)
    assert status.backups == 1 and status.newest_backup_age is not None and status.queued_notices == 1 and status.log_bytes > 0
    assert [name for name, _ in status.paused] == ["Ban"] and status.updater is None


def test_updater_state_is_read_safely(env, tmp_path):
    state = env.data.parent / "state"
    state.mkdir()
    (state / "updater.json").write_text(json.dumps({"current": "1.2.3", "previous": "1.2.2", "failed": ["1.2.4"] + ["x"] * 30,
                                                    "last_failure": "1.2.4:health", "last_success": 5}))
    configs, health = ConfigStore(env.conn), HealthStore(env.conn)
    info = env.console.status(health, configs).updater
    assert info["current"] == "1.2.3" and info["failed"][0] == "1.2.4" and len(info["failed"]) <= 10
    (state / "updater.json").write_text("{broken")
    assert env.console.status(health, configs).updater is None
    (state / "updater.json").write_text("[1]")
    assert env.console.status(health, configs).updater is None


# Emergency stop.
def test_stop_and_resume_are_stored_audited_and_idempotent(env):
    assert not env.console.stopped()
    assert env.console.set_stopped(ACTOR, True).ok and env.console.stopped()
    assert "Already stopped" in env.console.set_stopped(ACTOR, True).message
    assert ActionGuard(env.conn, clock=env.clock).is_paused()
    assert env.console.set_stopped(ACTOR, False).ok and not env.console.stopped()
    assert "Already running" in env.console.set_stopped(ACTOR, False).message
    assert [(e.area, e.summary) for e in env.console.audit()][:2] == [("Emergency Stop", "Resumed"), ("Emergency Stop", "Stopped")]


def test_status_reports_the_stop(env):
    configs, health = ConfigStore(env.conn), HealthStore(env.conn)
    assert not env.console.status(health, configs).stopped
    env.console.set_stopped(ACTOR, True)
    assert env.console.status(health, configs).stopped
