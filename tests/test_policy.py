
import pytest

from automod import db
from automod.authority import MemberView, available_actions, can_open_review, can_perform
from automod.breaker import CircuitBreaker
from automod.config import (
    ConfigError, ConfigStore, GuildConfig, load_settings, parse_config, read_env_file, render_template,
    validate_for_guild,
)
from automod.exemptions import AuthorView, exempt_reason
from automod.models import Action

G1, G2 = 100000000000000001, 100000000000000002
T = 1_800_000_000
OWNER, BOT = 500000000000000001, 500000000000000002
MOD_ROLE, MUTE_ROLE, EXEMPT_ROLE, EVERYONE = 600000000000000001, 600000000000000002, 600000000000000003, 600000000000000009
LOGS, ART, GENERAL = 700000000000000001, 700000000000000002, 700000000000000003

CFG = GuildConfig(
    log_channel_id=LOGS, moderator_role_id=MOD_ROLE,
    exempt_role_ids=frozenset({EXEMPT_ROLE}), promo_channel_ids=frozenset({ART}),
    trusted_user_ids=frozenset({42424242424242}),
)


def conn():
    c = db.connect(":memory:")
    db.migrate(c)
    return c


# Settings and credentials.
def test_settings_require_a_token_and_never_print_it():
    with pytest.raises(ConfigError):
        load_settings({})
    secret = "NOT-A-REAL-TOKEN-1234567890"  # scan:allow synthetic
    settings = load_settings({"AUTOMOD_DISCORD_TOKEN": secret, "AUTOMOD_DATA_DIR": "somewhere"})
    assert secret not in repr(settings) and secret not in str(settings)
    assert str(settings.data_dir) == "somewhere"
    with pytest.raises(ConfigError):
        load_settings({"AUTOMOD_DISCORD_TOKEN": secret, "AUTOMOD_LOG_LEVEL": "TRACE"})
    with pytest.raises(ConfigError):
        load_settings({"AUTOMOD_DISCORD_TOKEN": secret, "AUTOMOD_MAINTAINER_ID": "abc"})


def test_env_file_parser_executes_and_expands_nothing(tmp_path):
    path = tmp_path / "env"
    path.write_text('# comment\nAUTOMOD_DISCORD_TOKEN="abc"\nX=$(whoami)\nbad key=1\nlower=1\nEMPTY=\n', encoding="utf-8")
    values = read_env_file(path)
    assert values["AUTOMOD_DISCORD_TOKEN"] == "abc"
    assert values["X"] == "$(whoami)"  # taken literally
    assert "bad key" not in values and "lower" not in values


# Guild configuration.
def test_config_roundtrips_through_the_database():
    c = conn()
    store = ConfigStore(c)
    assert store.get(G1) is None
    store.save(G1, CFG, T)
    loaded = store.get(G1)
    assert loaded == CFG
    assert store.get(G2) is None  # configuration is per server
    store.save(G1, CFG, T + 1)
    assert store.guild_ids() == [G1]


def test_missing_required_settings_are_listed_in_plain_words():
    assert GuildConfig().missing_required() == ["Moderation Logs Channel", "Moderator Role"]
    assert CFG.missing_required() == []


@pytest.mark.parametrize(
    "bad",
    [
        {"log_channel_id": "abc"}, {"log_channel_id": -5}, {"log_channel_id": True}, {"moderator_role_id": 2**70},
        {"exempt_role_ids": [1] * 500}, {"exempt_role_ids": ["x"]},
        {"detection": {"established_message_count": 0}}, {"detection": {"established_message_count": 10**9}},
        {"detection": {"recent_account_days": "30"}}, {"detection": {"monitor_edits": "yes"}}, {"detection": "x"},
        {"reminder_offsets": [10]}, {"reminder_offsets": [7200, 3600]}, {"reminder_offsets": [3600] * 9},
        {"templates": {"ban": ""}}, {"templates": {"unknown": "x"}}, {"templates": {"ban": "x" * 5000}},
        {"template_enabled": {"ban": "yes"}},
    ],
)
def test_invalid_configuration_is_rejected(bad):
    with pytest.raises(ConfigError):
        parse_config(bad)


def test_corrupt_stored_configuration_is_rejected_not_trusted():
    for raw in ["not json", "[]", '"x"']:
        with pytest.raises(ConfigError):
            GuildConfig.from_json(raw)


def test_cross_server_roles_and_channels_are_refused():
    roles = frozenset({MOD_ROLE, MUTE_ROLE, EXEMPT_ROLE, EVERYONE})
    channels = frozenset({LOGS, ART, GENERAL})
    validate_for_guild(CFG, role_ids=roles, channel_ids=channels)
    foreign_role, foreign_channel = 650000000000000000, 750000000000000000
    cases = [
        GuildConfig(moderator_role_id=foreign_role),
        GuildConfig(log_channel_id=foreign_channel), GuildConfig(exempt_role_ids=frozenset({foreign_role})),
        GuildConfig(exempt_channel_ids=frozenset({foreign_channel})), GuildConfig(promo_channel_ids=frozenset({foreign_channel})),
    ]
    for bad in cases:
        with pytest.raises(ConfigError):
            validate_for_guild(bad, role_ids=roles, channel_ids=channels)


def test_templates_only_substitute_the_server_name():
    out = render_template("Hi {server} {user} {0} {__class__}", "Cool {user} Server")
    assert out == "Hi Cool {user} Server {user} {0} {__class__}"
    assert "{server}" not in CFG.templates["ban"] or render_template(CFG.templates["ban"], "X").count("X") == 1


def test_unknown_keys_cannot_inject_settings():
    assert parse_config({"nonsense": 1, "__class__": 2}) == GuildConfig()


# Exemptions.
def author(**kw):
    return AuthorView(user_id=kw.pop("user_id", 111111111111111), **kw)


def judged(a, channel=GENERAL, **kw):
    return exempt_reason(a, channel, CFG, owner_id=OWNER, own_user_id=BOT, **kw)


def test_regular_member_is_judged():
    assert judged(author()) is None


@pytest.mark.parametrize(
    ("view", "expected"),
    [
        (dict(user_id=BOT), "self"), (dict(is_bot=True), "bot"), (dict(is_webhook_or_system=True), "bot"),
        (dict(user_id=OWNER), "owner"), (dict(role_ids=frozenset({MOD_ROLE})), "staff"), (dict(is_staff=True), "staff"),
        (dict(user_id=42424242424242), "trusted_user"), (dict(role_ids=frozenset({EXEMPT_ROLE})), "protected_role"),
    ],
)
def test_exempt_authors(view, expected):
    assert judged(author(**view)) == expected


def test_channel_exemptions_include_threads_of_exempt_parents():
    assert judged(author(), channel=ART) == "promotional_channel"
    assert judged(author(), channel=123456789012345, parent_channel_id=ART) == "promotional_channel"
    assert judged(author(), channel=123456789012345, parent_channel_id=GENERAL) is None


# Circuit breaker.
def test_breaker_trips_on_three_users_in_five_minutes_and_holds_the_third():
    breaker = CircuitBreaker(conn())
    assert not breaker.record_flag(G1, 1, T).is_open
    assert not breaker.record_flag(G1, 2, T + 60).is_open
    third = breaker.record_flag(G1, 3, T + 120)
    assert third.is_open and "3 users" in third.reason and "5 minutes" in third.reason
    assert breaker.is_open(G1) and not breaker.is_open(G2)  # per server


def test_same_user_flagged_repeatedly_does_not_trip():
    breaker = CircuitBreaker(conn())
    for i in range(20):
        breaker.record_flag(G1, 1, T + i)
    assert not breaker.is_open(G1)


def test_slower_bursts_trip_the_longer_windows():
    breaker = CircuitBreaker(conn())
    for i in range(4):
        assert not breaker.record_flag(G1, 100 + i, T + i * 400).is_open  # never 3 within 5 minutes
    assert breaker.record_flag(G1, 104, T + 4 * 400).is_open  # five within an hour
    other = CircuitBreaker(conn())
    for i in range(9):
        assert not other.record_flag(G2, 200 + i, T + i * 9000).is_open
    assert other.record_flag(G2, 209, T + 9 * 9000).is_open  # ten within a day


def test_breaker_persists_and_does_not_close_when_the_window_passes():
    c = conn()
    first = CircuitBreaker(c)
    for user in (1, 2, 3):
        first.record_flag(G1, user, T)
    reopened = CircuitBreaker(c)  # "restart"
    assert reopened.is_open(G1)
    reopened.record_flag(G1, 99, T + 10 * 86400)  # far outside every window
    assert reopened.is_open(G1)


def test_breaker_closes_only_after_a_healthy_recheck_and_restarts_counting():
    c = conn()
    breaker = CircuitBreaker(c)
    for user in (1, 2, 3):
        breaker.record_flag(G1, user, T)
    assert breaker.close_after_recheck(G1, healthy=False) is False and breaker.is_open(G1)
    assert breaker.close_after_recheck(G1, healthy=True) is True and not breaker.is_open(G1)
    assert not breaker.record_flag(G1, 4, T + 5).is_open  # the old burst no longer counts


def test_owner_is_notified_about_a_trip_exactly_once():
    breaker = CircuitBreaker(conn())
    for user in (1, 2, 3):
        breaker.record_flag(G1, user, T)
    assert breaker.mark_owner_notified(G1, T) is True
    assert breaker.mark_owner_notified(G1, T + 1) is False
    assert breaker.state(G1).owner_notified


# Authority.
MOD = MemberView(user_id=1, role_ids=frozenset({MOD_ROLE}), top_role_position=10, ban_members=True, kick_members=True)
JUNIOR = MemberView(user_id=2, role_ids=frozenset({MOD_ROLE}), top_role_position=5)
RANDOM = MemberView(user_id=3, top_role_position=50, ban_members=True, kick_members=True, administrator=False)
TARGET = MemberView(user_id=9, top_role_position=1)


def test_only_reviewers_can_open_a_review():
    assert can_open_review(MOD, CFG).allowed
    assert can_open_review(MemberView(user_id=4, is_owner=True), CFG).allowed
    assert can_open_review(MemberView(user_id=4, administrator=True), CFG).allowed
    # Powerful permissions alone, without the moderator role, are not enough.
    assert not can_open_review(RANDOM, CFG).allowed
    assert available_actions(RANDOM, CFG) == []


def test_actions_offered_match_the_reviewers_permissions():
    assert available_actions(MOD, CFG) == [Action.BAN, Action.KICK, Action.MUTE, Action.WARN, Action.NO_ACTION, Action.FALSE_POSITIVE]
    assert available_actions(JUNIOR, CFG) == [Action.MUTE, Action.WARN, Action.NO_ACTION, Action.FALSE_POSITIVE]


def test_bot_permissions_cannot_be_borrowed_to_exceed_the_reviewer():
    assert not can_perform(Action.BAN, JUNIOR, CFG, target=TARGET).allowed  # no ban permission
    assert can_perform(Action.BAN, MOD, CFG, target=TARGET).allowed
    higher = MemberView(user_id=9, top_role_position=10)
    assert not can_perform(Action.BAN, MOD, CFG, target=higher).allowed  # equal rank
    assert not can_perform(Action.KICK, MOD, CFG, target=MemberView(user_id=9, top_role_position=99)).allowed
    assert can_perform(Action.BAN, MemberView(user_id=1, is_owner=True, top_role_position=0), CFG, target=higher).allowed


def test_owner_protected_and_departed_targets():
    assert not can_perform(Action.BAN, MOD, CFG, target=TARGET, target_is_owner=True).allowed
    assert not can_perform(Action.WARN, MOD, CFG, target=TARGET, target_protected=True).allowed
    assert can_perform(Action.BAN, MOD, CFG, target=None).allowed  # ban by id after they left
    assert not can_perform(Action.KICK, MOD, CFG, target=None).allowed
    assert can_perform(Action.FALSE_POSITIVE, JUNIOR, CFG, target=None).allowed


def test_losing_the_moderator_role_between_open_and_submit_is_caught():
    assert can_perform(Action.WARN, MOD, CFG, target=TARGET).allowed
    demoted = MemberView(user_id=1, role_ids=frozenset(), top_role_position=10, ban_members=True)
    assert not can_perform(Action.WARN, demoted, CFG, target=TARGET).allowed


def test_a_stored_configuration_with_an_old_mute_role_key_still_loads_and_drops_it():
    old = '{"log_channel_id": 700000000000000001, "moderator_role_id": 600000000000000001, "mute_role_id": 600000000000000002}'
    cfg = GuildConfig.from_json(old)
    assert cfg.log_channel_id == 700000000000000001 and not cfg.missing_required()
    assert "mute_role_id" not in cfg.to_json()
