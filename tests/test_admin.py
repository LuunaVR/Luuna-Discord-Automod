import pytest
from fakes import Clock

from automod import db
from automod.admin import AdminService, GuildStructure, probe_database
from automod.health import ChannelAccess, GuildSnapshot

G1, G2, G3 = 100000000000000001, 100000000000000002, 100000000000000003
OWNER, STRANGER, ADMIN = 510000000000000001, 510000000000000002, 510000000000000003
T = 1_800_000_000
GOOD = frozenset({"manage_messages", "moderate_members", "ban_members", "kick_members", "view_audit_log"})
ROLES = frozenset({600000000000000001, 600000000000000002, 600000000000000003, 600000000000000009})
CHANNELS = frozenset({700000000000000001, 700000000000000002})
STRUCTURE = GuildStructure(
    ROLES, CHANNELS,
    roles=((600000000000000001, "Moderators"), (600000000000000002, "Muted"), (600000000000000003, "Artists")),
    channels=((700000000000000001, "mod-logs", "Staff"), (700000000000000002, "general", "Chat")),
)
LOGS, MODROLE, OTHER_ROLE = 700000000000000001, 600000000000000001, 600000000000000002


class FakeAdminGateway:
    def __init__(self):
        self.owners = {G1: OWNER, G2: OWNER, G3: STRANGER}
        self.names = {G1: "Alpha", G2: "Beta", G3: "Gamma"}
        self.broken = False

    async def owned_guilds(self, user_id):
        return [(g, self.names[g]) for g, o in self.owners.items() if o == user_id]

    async def owner_id(self, guild_id):
        return self.owners.get(guild_id)

    async def guild_name(self, guild_id):
        return self.names[guild_id]

    async def guild_structure(self, guild_id):
        return STRUCTURE if guild_id in self.owners else None

    async def snapshot(self, guild_id, cfg):
        return GuildSnapshot(
            connected=not self.broken, bot_permissions=GOOD,
            channels=(ChannelAccess(1, True, True, True),),
        )


@pytest.fixture
def env():
    conn = db.connect(":memory:")
    db.migrate(conn)
    clock = Clock(T)
    gw = FakeAdminGateway()
    svc = AdminService(conn, gw, clock=clock)
    return type("Env", (), {"conn": conn, "clock": clock, "gw": gw, "svc": svc})


# The trigger.
@pytest.mark.parametrize("text", ["automod", "AutoMod", "  automod  ", "AUTOMOD\n", "\tAutoMod "])
async def test_trigger_accepts_exact_case_insensitive_match_ignoring_whitespace(env, text):
    result = await env.svc.handle_dm(OWNER, text)
    assert result.kind == "select"  # the owner has two servers


@pytest.mark.parametrize("text", ["", "auto mod", "automod please", "!automod", "/automod", "automods", "hey automod", "automod\nmore"])
async def test_anything_else_is_ignored(env, text):
    assert (await env.svc.handle_dm(OWNER, text)).kind == "ignore"
    assert env.svc.sessions._by_id == {}


async def test_non_owners_are_ignored_silently_even_with_admin_rights(env):
    assert (await env.svc.handle_dm(ADMIN, "automod")).kind == "ignore"  # administrator of a server is not its owner
    assert (await env.svc.handle_dm(999, "automod")).kind == "ignore"
    assert env.svc.sessions._by_id == {}


async def test_single_owned_server_goes_straight_to_its_panel(env):
    result = await env.svc.handle_dm(STRANGER, "automod")
    assert result.kind == "panel" and result.session.guild_id == G3


async def test_multiple_servers_offer_a_menu_of_only_owned_servers(env):
    result = await env.svc.handle_dm(OWNER, "automod")
    assert result.kind == "select" and [g for g, _ in result.servers] == [G1, G2]
    assert G3 not in result.session.server_ids


async def test_ownership_is_confirmed_server_by_server(env):
    class Liar(FakeAdminGateway):
        async def owned_guilds(self, user_id):  # claims a server the person does not own
            return [(G1, "Alpha"), (G3, "Gamma")]

    svc = AdminService(env.conn, Liar(), clock=env.clock)
    result = await svc.handle_dm(OWNER, "automod")
    assert result.kind == "panel" and result.session.server_ids == (G1,)


def test_server_menu_paginates_past_discords_limit(env):
    session = env.svc.sessions.start(OWNER)
    owned = [(100000000000000000 + i, f"S{i}") for i in range(60)]
    first, has_prev, has_next = env.svc.page_of_servers(session, owned)
    assert len(first) == 25 and not has_prev and has_next
    session.page = 2
    last, has_prev, has_next = env.svc.page_of_servers(session, owned)
    assert len(last) == 10 and has_prev and not has_next


async def test_server_choice_must_be_one_that_was_offered_and_is_still_owned(env):
    session = (await env.svc.handle_dm(OWNER, "automod")).session
    assert await env.svc.choose_server(session, str(G3)) is None  # not offered
    assert await env.svc.choose_server(session, "not a number") is None
    assert await env.svc.choose_server(session, "99999999999999999999999") is None
    env.gw.owners[G2] = STRANGER  # ownership moved after the menu was shown
    assert await env.svc.choose_server(session, str(G2)) is None
    assert await env.svc.choose_server(session, str(G1)) == G1 and session.guild_id == G1


# Sessions.
async def test_session_belongs_to_one_owner(env):
    session = (await env.svc.handle_dm(STRANGER, "automod")).session
    assert (await env.svc.authorize(session.id, STRANGER))[0] is session
    assert (await env.svc.authorize(session.id, OWNER)) == (None, "foreign")
    assert (await env.svc.authorize("0" * 16, STRANGER)) == (None, "unknown")


async def test_new_session_invalidates_the_previous_one(env):
    first = (await env.svc.handle_dm(OWNER, "automod")).session
    second = (await env.svc.handle_dm(OWNER, "automod")).session
    assert first.id != second.id
    assert (await env.svc.authorize(first.id, OWNER)) == (None, "unknown")
    assert (await env.svc.authorize(second.id, OWNER))[0] is second


async def test_sessions_expire_after_thirty_minutes_of_inactivity(env):
    session = (await env.svc.handle_dm(STRANGER, "automod")).session
    env.clock.advance(1799)
    assert (await env.svc.authorize(session.id, STRANGER))[1] == "ok"  # activity restarts the clock
    env.clock.advance(1801)
    assert (await env.svc.authorize(session.id, STRANGER)) == (None, "expired")
    assert env.svc.sessions.expired() == []  # expired sessions are removed once noticed


async def test_idle_sessions_are_reported_so_their_buttons_can_be_disabled(env):
    session = (await env.svc.handle_dm(STRANGER, "automod")).session
    env.clock.advance(1900)
    assert [s.id for s in env.svc.sessions.expired()] == [session.id]


async def test_ownership_transfer_revokes_access_immediately(env):
    session = (await env.svc.handle_dm(STRANGER, "automod")).session
    env.gw.owners[G3] = OWNER  # the server was handed over
    assert (await env.svc.authorize(session.id, STRANGER)) == (None, "revoked")
    again = await env.svc.handle_dm(STRANGER, "automod")
    assert again.kind == "ignore"
    assert (await env.svc.handle_dm(OWNER, "automod")).kind == "select"  # the new owner now sees it


# Configuration.
GOOD_UPDATE = {"log_channel_id": LOGS, "moderator_role_id": MODROLE}


async def test_configuration_is_validated_saved_and_rechecked(env):
    session = (await env.svc.handle_dm(OWNER, "automod")).session
    await env.svc.choose_server(session, str(G1))
    result = await env.svc.save_config(session, GOOD_UPDATE)
    assert result.ok and result.report.status == "healthy"
    assert env.svc.current_config(G1).moderator_role_id == MODROLE
    assert env.svc.health.monitoring_active(G1)  # monitoring starts on its own, no enable button
    assert env.svc.configs.get(G2) is None  # other servers untouched


async def test_invalid_configuration_saves_nothing(env):
    session = (await env.svc.handle_dm(OWNER, "automod")).session
    await env.svc.choose_server(session, str(G1))
    foreign = {"log_channel_id": 799999999999999999}
    for bad in (foreign, {"moderator_role_id": 699999999999999999}, {"exempt_role_ids": [699999999999999999]},
                {"mute_role_id": MODROLE},  # there is no mute role setting any more
                {"detection": {"established_message_count": 0}}, {"unknown_setting": 1}, {"log_channel_id": "x"}):
        result = await env.svc.save_config(session, bad)
        assert not result.ok and result.message, bad
    assert env.svc.configs.get(G1) is None


async def test_changes_merge_with_existing_settings(env):
    session = (await env.svc.handle_dm(OWNER, "automod")).session
    await env.svc.choose_server(session, str(G1))
    await env.svc.save_config(session, GOOD_UPDATE)
    await env.svc.save_config(session, {"exempt_role_ids": [600000000000000003], "detection": {"established_message_count": 40}})
    cfg = env.svc.current_config(G1)
    assert cfg.moderator_role_id == MODROLE and cfg.exempt_role_ids == {600000000000000003}
    assert cfg.detection.established_message_count == 40 and cfg.detection.kick_suggestion_account_days == 60
    await env.svc.save_config(session, {"exempt_role_ids": []})  # optional exemptions may be emptied
    assert env.svc.current_config(G1).exempt_role_ids == frozenset()


async def test_optional_settings_are_not_required(env):
    session = (await env.svc.handle_dm(OWNER, "automod")).session
    await env.svc.choose_server(session, str(G1))
    assert (await env.svc.save_config(session, GOOD_UPDATE)).ok  # no exemptions, no templates, nothing else needed


async def test_secrets_cannot_be_configured_through_discord(env):
    session = (await env.svc.handle_dm(OWNER, "automod")).session
    await env.svc.choose_server(session, str(G1))
    for key in ("token", "AUTOMOD_DISCORD_TOKEN", "github_token", "database_path", "data_dir"):
        assert not (await env.svc.save_config(session, {key: "x"})).ok


# Panel, recheck and the circuit breaker.
async def test_panel_reports_status_and_counts(env):
    session = (await env.svc.handle_dm(STRANGER, "automod")).session
    panel = await env.svc.panel(session)
    assert panel.name == "Gamma" and panel.summary.status == "Unhealthy" and panel.summary.configuration == "Incomplete"
    assert panel.summary.database == "Connected" and panel.stats.pending == 0 and panel.checked_at == T


async def test_recheck_closes_a_tripped_breaker_only_when_healthy(env):
    session = (await env.svc.handle_dm(OWNER, "automod")).session
    await env.svc.choose_server(session, str(G1))
    await env.svc.save_config(session, GOOD_UPDATE)
    for user in (1, 2, 3):
        env.svc.breaker.record_flag(G1, user, T)
    env.gw.broken = True
    report, closed = await env.svc.recheck(session)
    assert report.status == "unhealthy" and closed is False and env.svc.breaker.is_open(G1)
    env.gw.broken = False
    report, closed = await env.svc.recheck(session)
    assert report.status == "healthy" and closed is True and not env.svc.breaker.is_open(G1)


async def test_recheck_never_touches_other_servers_breakers(env):
    session = (await env.svc.handle_dm(OWNER, "automod")).session
    await env.svc.choose_server(session, str(G1))
    await env.svc.save_config(session, GOOD_UPDATE)
    for user in (1, 2, 3):
        env.svc.breaker.record_flag(G2, user, T)
    await env.svc.recheck(session)
    assert env.svc.breaker.is_open(G2)


def test_database_probe_reports_problems(env):
    assert probe_database(env.conn) == (True, True)
    env.conn.execute("DROP TABLE guild_config")
    assert probe_database(env.conn) == (False, False)


# The Test function.
async def test_simulation_uses_the_real_engine_and_changes_nothing(env):
    session = (await env.svc.handle_dm(STRANGER, "automod")).session
    ad = "commissions are open! dm me to book your slot, special discount, prices start at $20"
    result = env.svc.run_test(session, ad, "2", "0", "0")
    assert result.ok and result.detected == "art_commission_spam" and result.automatic == "DELETE"  # delete is the default, muting is a choice
    assert result.suggested == "BAN" and "Art commission solicitation." in result.factors
    clean = env.svc.run_test(session, "hello chat", "2", "0", "0")
    assert clean.ok and clean.detected is None
    # No cases, no breaker flags, no statistics were created.
    assert env.conn.execute("SELECT COUNT(*) AS n FROM cases").fetchone()["n"] == 0
    assert env.conn.execute("SELECT COUNT(*) AS n FROM breaker_flags").fetchone()["n"] == 0
    assert env.svc.breaker.is_open(G3) is False


async def test_simulation_inputs_are_validated(env):
    session = (await env.svc.handle_dm(STRANGER, "automod")).session
    for args in [("", "1", "1", "1"), ("x", "-1", "1", "1"), ("x", "1", "abc", "1"), ("x", "1", "1", "1.5"), ("x", "99999", "1", "1")]:
        result = env.svc.run_test(session, *args)
        assert not result.ok and result.errors, args


async def test_simulation_respects_the_servers_own_settings(env):
    session = (await env.svc.handle_dm(OWNER, "automod")).session
    await env.svc.choose_server(session, str(G1))
    await env.svc.save_config(session, {**GOOD_UPDATE, "detection": {"established_message_count": 3}})
    ad = "commissions are open! dm me to book your slot, special discount, prices start at $20"
    assert env.svc.run_test(session, ad, "2", "0", "2").suggested == "BAN"  # still a newcomer
    assert env.svc.run_test(session, ad, "2", "0", "3").suggested == "WARN"  # now established


async def test_simulation_shows_delete_and_mute_only_when_the_server_turned_it_on(env):
    session = (await env.svc.handle_dm(OWNER, "automod")).session
    await env.svc.choose_server(session, str(G1))
    await env.svc.save_config(session, {**GOOD_UPDATE, "detection": {"automatic_action": "delete_and_mute"}})
    ad = "commissions are open! dm me to book your slot, special discount, prices start at $20"
    assert env.svc.run_test(session, ad, "2", "0", "0").automatic == "DELETE & MUTE"
    await env.svc.save_config(session, {"detection": {"automatic_action": "none"}})
    assert env.svc.run_test(session, ad, "2", "0", "0").automatic == "NONE"


# Testing with a real user id.
LEFT = 530000000000000099


async def test_a_user_id_supplies_the_real_account_age_and_message_count(env):
    session = (await env.svc.handle_dm(OWNER, "automod")).session
    await env.svc.choose_server(session, str(G1))
    from datetime import datetime, timezone
    now = datetime.fromtimestamp(T, tz=timezone.utc)
    env.svc.activity.ensure_channels(G1, [1], now)  # the history scan has finished, so counts are trusted
    env.svc.activity.claim_next(G1)
    env.svc.activity.apply_page(G1, 1, {}, None, True, now)
    assert env.svc.activity.finish_if_complete(G1, now)
    ad = "my commissions are open, dm me"
    result = env.svc.run_test(session, ad, "", "", "", f"<@{LEFT}>")  # the three number fields are ignored
    assert result.ok and result.sendable and result.user_id == LEFT and result.detected
    assert "real account age" in result.notes and "0 known messages" in result.notes
    assert result.suggested == "KICK"  # the account is years old
    from automod.snowflake import snowflake_seconds
    recent = ((T * 1000 - 1_420_070_400_000 - 3 * 86_400_000) << 22) + 5  # an account made three days ago
    assert env.svc.run_test(session, ad, "", "", "", str(recent)).suggested == "BAN"
    quiet = env.svc.run_test(session, "good morning everyone", "", "", "", str(LEFT))
    assert quiet.ok and quiet.detected is None and not quiet.sendable and quiet.user_id == LEFT
    assert snowflake_seconds(LEFT) < T


async def test_a_bad_user_id_or_message_is_rejected_and_a_blank_id_uses_the_fields(env):
    session = (await env.svc.handle_dm(OWNER, "automod")).session
    await env.svc.choose_server(session, str(G1))
    for bad in ("abc", "123", "5" * 25, str((T * 1000 + 10 * 86_400_000 - 1_420_070_400_000) << 22)):
        assert not env.svc.run_test(session, "hello", "", "", "", bad).ok, bad
    assert not env.svc.run_test(session, "   ", "", "", "", str(LEFT)).ok  # a message is still required
    assert env.svc.run_test(session, "my commissions are open", "2", "0", "0", "  ").sendable is False  # no id: plain simulation
    assert not env.svc.run_test(session, "my commissions are open", "", "", "").ok  # and then the numbers are required
