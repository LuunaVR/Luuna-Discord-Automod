import asyncio
import inspect
from datetime import timedelta
from types import SimpleNamespace

import aiohttp
import discord
import pytest

from automod import discord_gateway as dg
from automod import ports
from automod.admin import AdminGateway
from automod.ports import Outcome


def http_error(cls, status):
    return cls(SimpleNamespace(status=status, reason="x"), "boom")


# Failure classification.
@pytest.mark.parametrize(
    ("exc", "outcome", "detail"),
    [
        (http_error(discord.Forbidden, 403), Outcome.FAILED, "forbidden"),
        (http_error(discord.NotFound, 404), Outcome.FAILED, "not_found"),
        (http_error(discord.HTTPException, 400), Outcome.FAILED, "http_400"),
        (http_error(discord.HTTPException, 429), Outcome.UNCERTAIN, "http_429"),
        (http_error(discord.HTTPException, 500), Outcome.UNCERTAIN, "http_500"),
        (http_error(discord.HTTPException, 503), Outcome.UNCERTAIN, "http_503"),
        (asyncio.TimeoutError(), Outcome.UNCERTAIN, "network"),
        (aiohttp.ClientConnectionError(), Outcome.UNCERTAIN, "network"),
        (ConnectionResetError(), Outcome.UNCERTAIN, "network"),
        (RuntimeError("Authorization: Bot SECRET"), Outcome.UNCERTAIN, "RuntimeError"),
    ],
)
def test_failures_map_to_failed_or_uncertain_without_leaking_messages(exc, outcome, detail):
    result = dg.classify(exc)
    assert result.outcome is outcome and result.detail == detail
    assert "SECRET" not in result.detail and "boom" not in result.detail


# The adapter implements every port.
def test_adapter_implements_the_full_gateway_and_admin_protocols():
    from automod.guard import GuardedGateway

    for protocol in (ports.Gateway, AdminGateway):
        for name, _ in inspect.getmembers(protocol, inspect.isfunction):
            if name.startswith("_"):
                continue
            # Rate limit state belongs to the guard that wraps the adapter, not to the adapter itself.
            if name != "throttle_status":
                assert hasattr(dg.DiscordGateway, name), name
                assert inspect.iscoroutinefunction(getattr(dg.DiscordGateway, name)), name
            # The guard is what the rest of the application uses, so it must cover every method too.
            assert inspect.iscoroutinefunction(getattr(GuardedGateway, name)), name


# Behaviour with scripted Discord responses.
class FakeChannel:
    def __init__(self, error=None):
        self.error = error
        self.id = 1

    def get_partial_message(self, message_id):
        error = self.error

        async def delete():
            if error:
                raise error

        return SimpleNamespace(delete=delete)


class FakeGuild:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def get_member(self, user_id):
        return None

    def get_role(self, role_id):
        return None


class FakeClient:
    def __init__(self, channel=None, guild=None, user=None):
        self._channel, self._guild, self._user = channel, guild, user

    def get_channel(self, channel_id):
        return self._channel

    def get_guild(self, guild_id):
        return self._guild

    def get_user(self, user_id):
        return self._user

    async def fetch_user(self, user_id):
        return self._user


def gateway(**kw):
    return dg.DiscordGateway(FakeClient(**kw), SimpleNamespace(get=lambda g: None))


async def test_delete_message_outcomes():
    assert (await gateway(channel=FakeChannel()).delete_message(1, 1, 1)).outcome is Outcome.OK
    gone = await gateway(channel=FakeChannel(http_error(discord.NotFound, 404))).delete_message(1, 1, 1)
    assert gone.outcome is Outcome.OK and gone.detail == "already_gone"
    assert (await gateway(channel=FakeChannel(http_error(discord.Forbidden, 403))).delete_message(1, 1, 1)).outcome is Outcome.FAILED
    assert (await gateway(channel=FakeChannel(http_error(discord.HTTPException, 502))).delete_message(1, 1, 1)).outcome is Outcome.UNCERTAIN
    assert (await gateway(channel=None).delete_message(1, 1, 1)).outcome is Outcome.FAILED


async def test_closed_direct_messages_are_a_clean_failure():
    async def send(**kw):
        raise http_error(discord.Forbidden, 403)

    result = await gateway(user=SimpleNamespace(send=send)).send_dm(5, "hello")
    assert result.outcome is Outcome.FAILED and result.detail == "forbidden"


async def test_direct_messages_never_ping_and_suppress_embeds():
    seen = {}

    async def send(**kw):
        seen.update(kw)

    await gateway(user=SimpleNamespace(send=send)).send_dm(5, "hello @everyone " + "x" * 5000)
    assert seen["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    assert seen["suppress_embeds"] is True and len(seen["content"]) <= 2000


async def test_ban_and_kick_outcomes_and_reason_length():
    calls = {}

    class G(FakeGuild):
        async def ban(self, user, **kw):
            calls["ban"] = kw
            if self.fail:
                raise self.fail

        async def kick(self, user, **kw):
            calls["kick"] = kw

    ok = gateway(guild=G(fail=None))
    assert (await ok.ban(1, 5, "r" * 1000)).outcome is Outcome.OK
    assert len(calls["ban"]["reason"]) <= 400 and calls["ban"]["delete_message_seconds"] == 0  # no history is deleted by us
    assert (await gateway(guild=G(fail=http_error(discord.Forbidden, 403))).ban(1, 5, "r")).outcome is Outcome.FAILED
    assert (await gateway(guild=G(fail=http_error(discord.HTTPException, 500))).ban(1, 5, "r")).outcome is Outcome.UNCERTAIN
    assert (await ok.kick(1, 5, "r")).outcome is Outcome.OK
    assert (await gateway(guild=None).ban(1, 5, "r")).outcome is Outcome.FAILED


async def test_is_banned_distinguishes_unknown_from_not_banned():
    class G(FakeGuild):
        async def fetch_ban(self, user):
            if self.error:
                raise self.error
            return object()

    assert await gateway(guild=G(error=None)).is_banned(1, 5) is True
    assert await gateway(guild=G(error=http_error(discord.NotFound, 404))).is_banned(1, 5) is False
    assert await gateway(guild=G(error=http_error(discord.Forbidden, 403))).is_banned(1, 5) is None
    assert await gateway(guild=G(error=http_error(discord.HTTPException, 500))).is_banned(1, 5) is None
    assert await gateway(guild=None).is_banned(1, 5) is None


async def test_member_lookup_states():
    class G(FakeGuild):
        async def fetch_member(self, user_id):
            if self.error:
                raise self.error

    assert (await gateway(guild=G(error=http_error(discord.NotFound, 404))).get_member(1, 5)).status == "absent"
    assert (await gateway(guild=G(error=http_error(discord.HTTPException, 500))).get_member(1, 5)).status == "unknown"
    assert (await gateway(guild=None).get_member(1, 5)).status == "unknown"


async def test_timeouts_on_a_member_who_left_fail_cleanly():
    class G(FakeGuild):
        async def fetch_member(self, user_id):
            raise http_error(discord.NotFound, 404)

    for call in (gateway(guild=G()).timeout_member, gateway(guild=G()).clear_timeout):
        result = await call(1, 5, "reason")
        assert result.outcome is Outcome.FAILED and result.detail == "member_gone"


async def test_timeout_uses_discords_own_timeout_for_the_longest_allowed_time_and_lifting_passes_none():
    calls = []

    class Member:
        async def timeout(self, until, *, reason=None):
            calls.append((until, reason))
            if self.fail:
                raise self.fail

        fail = None

    class G(FakeGuild):
        def get_member(self, user_id):
            return self.member

    member = Member()
    gw = gateway(guild=G(member=member))
    assert (await gw.timeout_member(1, 5, "r" * 1000)).outcome is Outcome.OK
    assert calls[0][0] == timedelta(days=dg.TIMEOUT_DAYS) and dg.TIMEOUT_DAYS == 28 and len(calls[0][1]) <= 400
    assert (await gw.clear_timeout(1, 5, "done")).outcome is Outcome.OK and calls[1][0] is None
    member.fail = http_error(discord.Forbidden, 403)
    assert (await gw.timeout_member(1, 5, "r")).outcome is Outcome.FAILED  # for example someone above the bot
    member.fail = http_error(discord.HTTPException, 500)
    assert (await gw.clear_timeout(1, 5, "r")).outcome is Outcome.UNCERTAIN


async def test_can_mute_comes_from_the_timeout_permission_not_from_roles():
    class Perms:
        def __init__(self, **kw):
            self.manage_roles = False
            self.moderate_members = False
            self.ban_members = False
            self.kick_members = False
            self.administrator = False
            self.__dict__.update(kw)

    class Chan:
        def permissions_for(self, me):
            return SimpleNamespace(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True)

    class G(FakeGuild):
        def get_channel(self, channel_id):
            return None

        def get_channel_or_thread(self, channel_id):
            return Chan()

    def check(**perms):
        guild = G(me=SimpleNamespace(guild_permissions=Perms(**perms)))
        return gateway(guild=guild).can_act(1, 1, 1)

    assert (await check(moderate_members=True)).can_mute
    assert not (await check(manage_roles=True)).can_mute  # roles no longer matter
    assert (await check(administrator=True)).can_mute


def test_attachment_metadata_keeps_no_urls_and_is_bounded():
    message = SimpleNamespace(attachments=[
        SimpleNamespace(filename="../../etc/passwd" + "x" * 500, size=10, content_type="image/png", url="https://cdn.example/?sig=SECRET")
        for _ in range(50)
    ])
    meta = dg.attachment_metadata(message)
    assert len(meta) == 20 and all(set(m) == {"name", "size", "content_type"} for m in meta)
    assert all(len(m["name"]) <= 200 for m in meta) and "SECRET" not in str(meta)


async def test_ban_message_removal_is_clamped_to_what_discord_allows():
    seen = []

    class G(FakeGuild):
        async def ban(self, user, **kw):
            seen.append(kw["delete_message_seconds"])

    gw = gateway(guild=G())
    for requested in (604800, 10**9, -5, 0):
        await gw.ban(1, 5, "reason", requested)
    assert seen == [604800, 604800, 0, 0]
