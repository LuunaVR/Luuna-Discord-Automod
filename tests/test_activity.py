import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest

from automod import db
from automod.activity import ActivityStore
from automod.scanner import PAGE_SIZE, HistoryScanner, PageMessage, RateLimiter, ScanBlocked
from automod.snowflake import snowflake_from_datetime

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
GUILD = 100000000000000001
OTHER_GUILD = 100000000000000002
BOUNDARY = snowflake_from_datetime(NOW)


def mid(days_ago: float, n: int = 0) -> int:
    return snowflake_from_datetime(NOW - timedelta(days=days_ago)) + n


def msg(days_ago, n, author, counts=True):
    return PageMessage(mid(days_ago, n), author, counts)


@pytest.fixture
def store():
    conn = db.connect(":memory:")
    db.migrate(conn)
    return ActivityStore(conn)


class FakeSource:
    def __init__(self, data, blocked=(), fail=None):
        self.data = {c: sorted(ms, key=lambda m: -m.id) for c, ms in data.items()}
        self.blocked = set(blocked)
        self.fail = fail
        self.calls = 0
        self.inflight = 0
        self.max_inflight = 0

    async def channels(self, guild_id):
        return sorted(self.data)

    async def page(self, channel_id, before_id, limit):
        if channel_id in self.blocked:
            raise ScanBlocked("no_access")
        self.calls += 1
        if self.fail:
            self.fail(channel_id, self.calls)
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        await asyncio.sleep(0)
        self.inflight -= 1
        return [m for m in self.data[channel_id] if m.id < before_id][:limit]


async def no_sleep(_):
    return None


def scanner(store, source, **kw):
    kw.setdefault("requests_per_second", 10_000)
    kw.setdefault("sleep", no_sleep)
    kw.setdefault("backoff_seconds", 0)
    return HistoryScanner(store, source, **kw)


def many(channel_authors, count, days_ago=10):
    return [msg(days_ago, i, channel_authors[i % len(channel_authors)]) for i in range(count)]


def count_of(store, user, guild=GUILD):
    return store.prior_count(guild, user, established_at=10**9)


async def test_counts_authors_across_pages_without_content():
    conn = db.connect(":memory:")
    db.migrate(conn)
    store = ActivityStore(conn)
    source = FakeSource({1: many([11, 12, 13], 250), 2: many([11], 40, days_ago=200)})
    summary = await scanner(store, source).run(GUILD, NOW)
    assert summary.complete and summary.channels_done == 2 and summary.messages_counted == 290
    assert store.prior_count(GUILD, 11, 25) == 84 + 40
    assert store.prior_count(GUILD, 12, 25) == 83
    assert store.prior_count(GUILD, 13, 25) == 83
    assert store.prior_count(GUILD, 99, 25) == 0  # complete scan: never seen means zero
    # Only identifiers and counts exist in the schema, there is no column that could hold content.
    columns = {r["name"] for t in ("author_activity", "scan_channels", "guild_scan")
               for r in conn.execute(f"PRAGMA table_info({t})")}
    assert not {"content", "text", "message", "body", "attachments"} & columns


async def test_bots_and_system_messages_are_not_counted(store):
    data = {1: [msg(5, 0, 7), msg(5, 1, 8, counts=False), msg(5, 2, 8, counts=False)]}
    await scanner(store, FakeSource(data)).run(GUILD, NOW)
    assert count_of(store, 7) == 1 and count_of(store, 8) == 0


async def test_lookback_window_and_boundary_are_respected(store):
    data = {1: [msg(400, 0, 5), msg(366, 0, 5), msg(364, 0, 5), msg(1, 0, 5),
                PageMessage(BOUNDARY + 1, 5, True)]}  # newer than the boundary: live counting owns it
    await scanner(store, FakeSource(data)).run(GUILD, NOW, lookback_days=365)
    assert count_of(store, 5) == 2


async def test_scan_stops_early_once_past_the_cutoff(store):
    old = [msg(500, i, 5) for i in range(300)]
    recent = [msg(1, i, 5) for i in range(30)]
    source = FakeSource({1: old + recent})
    await scanner(store, source).run(GUILD, NOW)
    assert count_of(store, 5) == 30
    assert source.calls <= 2  # did not page through 300 ancient messages


async def test_interrupted_scan_resumes_without_double_counting(store):
    data = {1: many([1, 2], 450), 2: many([2, 3], 130, days_ago=3)}
    expected = Counter(m.author_id for ms in data.values() for m in ms)

    stop_after = {"requests": 2}
    source = FakeSource(data)
    first = scanner(store, source, max_concurrency=1)
    summary = await first.run(GUILD, NOW, should_stop=lambda: source.calls >= stop_after["requests"])
    assert summary.stopped and not summary.complete
    assert store.progress(GUILD).complete is False

    resumed = scanner(store, FakeSource(data), max_concurrency=1)
    final = await resumed.run(GUILD, NOW + timedelta(minutes=5))
    assert final.complete
    for user, total in expected.items():
        assert count_of(store, user) == total


async def test_crash_mid_channel_resumes_from_committed_cursor(store):
    data = {1: many([1, 2, 3], 230)}
    expected = Counter(m.author_id for m in data[1])
    store.ensure_channels(GUILD, [1], NOW)
    store.claim_next(GUILD)
    page = sorted(data[1], key=lambda m: -m.id)[:PAGE_SIZE]
    store.apply_page(GUILD, 1, Counter(m.author_id for m in page), min(m.id for m in page), False, NOW)
    # The process dies here. A fresh store and scanner pick up the running channel.
    fresh_store = ActivityStore(store._conn)
    assert (await scanner(fresh_store, FakeSource(data)).run(GUILD, NOW)).complete
    for user, total in expected.items():
        assert count_of(fresh_store, user) == total


async def test_unreadable_channels_are_skipped_and_reported(store):
    source = FakeSource({1: many([1], 5), 2: many([2], 5)}, blocked={2})
    summary = await scanner(store, source).run(GUILD, NOW)
    assert summary.channels_skipped == 1 and summary.channels_done == 1 and summary.complete
    assert store.progress(GUILD).skipped == 1
    assert count_of(store, 2) == 0


async def test_transient_errors_are_retried(store):
    def flaky(channel, call):
        if call <= 2:
            raise RuntimeError("temporary")

    source = FakeSource({1: many([1], 20)}, fail=flaky)
    summary = await scanner(store, source).run(GUILD, NOW)
    assert summary.complete and summary.channels_failed == 0 and count_of(store, 1) == 20


async def test_persistent_failure_leaves_channel_pending_and_scan_incomplete(store):
    def broken(channel, call):
        raise RuntimeError("token=secret-value should never be stored")

    summary = await scanner(store, FakeSource({1: many([1], 20)}, fail=broken)).run(GUILD, NOW)
    assert summary.channels_failed == 1 and not summary.complete
    assert summary.failures == ["1:RuntimeError"]  # exception type only, no message
    assert store.progress(GUILD).pending == 1
    assert store.prior_count(GUILD, 1, established_at=25) is None


async def test_concurrency_and_request_rate_are_capped(store):
    source = FakeSource({c: many([c], 30) for c in range(1, 8)})
    await scanner(store, source, max_concurrency=2).run(GUILD, NOW)
    assert source.max_inflight <= 2

    clock = {"t": 0.0}
    slept = []

    async def fake_sleep(delay):
        slept.append(delay)
        clock["t"] += delay

    limiter = RateLimiter(4, monotonic=lambda: clock["t"], sleep=fake_sleep)
    for _ in range(5):
        await limiter.wait()
    assert clock["t"] == pytest.approx(1.0)  # 4 per second: five calls span a full second
    assert all(d <= 0.25 + 1e-9 for d in slept)


async def test_misbehaving_source_cannot_loop_or_double_count(store):
    class Stuck(FakeSource):
        async def page(self, channel_id, before_id, limit):
            return [PageMessage(mid(5, i), 1, True) for i in range(PAGE_SIZE)]

    summary = await scanner(store, Stuck({1: []})).run(GUILD, NOW)
    assert summary.complete
    assert count_of(store, 1) == PAGE_SIZE


async def test_rerunning_a_finished_scan_does_nothing(store):
    source = FakeSource({1: many([1], 10)})
    await scanner(store, source).run(GUILD, NOW)
    calls = source.calls
    summary = await scanner(store, source).run(GUILD, NOW + timedelta(hours=1))
    assert source.calls == calls and summary.complete and count_of(store, 1) == 10


async def test_new_channel_after_completion_reopens_the_scan(store):
    await scanner(store, FakeSource({1: many([1], 3)})).run(GUILD, NOW)
    assert store.is_complete(GUILD)
    later = NOW + timedelta(days=2)
    summary = await scanner(store, FakeSource({1: many([1], 3), 2: many([2], 4, days_ago=1)})).run(GUILD, later)
    assert summary.complete and count_of(store, 2) == 4 and count_of(store, 1) == 3


async def test_guilds_are_isolated(store):
    await scanner(store, FakeSource({1: many([5], 7)})).run(GUILD, NOW)
    await scanner(store, FakeSource({1: many([5], 2)})).run(OTHER_GUILD, NOW)
    assert count_of(store, 5, GUILD) == 7 and count_of(store, 5, OTHER_GUILD) == 2


# Live counting versus the scan.
def test_live_counting_is_disjoint_from_the_scan(store):
    store.ensure_channels(GUILD, [1], NOW)
    assert not store.record_live(GUILD, 1, BOUNDARY, 5)  # at or below the boundary: the scan owns it
    assert not store.record_live(GUILD, 1, BOUNDARY - 10, 5)
    assert store.record_live(GUILD, 1, BOUNDARY + 10, 5)
    assert not store.record_live(GUILD, 1, BOUNDARY + 10, 5)  # duplicate gateway delivery
    assert store.record_live(GUILD, 1, BOUNDARY + 20, 5)
    assert not store.record_live(GUILD, 2, BOUNDARY + 30, 5)  # unregistered channel
    assert not store.record_live(OTHER_GUILD, 1, BOUNDARY + 30, 5)  # other guild
    assert store.prior_count(GUILD, 5, established_at=1) == 2


async def test_scan_plus_live_counts_each_message_once(store):
    data = {1: many([5], 12)}
    store.ensure_channels(GUILD, [1], NOW)
    assert store.record_live(GUILD, 1, BOUNDARY + 5, 5)  # arrives while the scan is still pending
    await scanner(store, FakeSource(data)).run(GUILD, NOW)
    assert count_of(store, 5) == 13


# What the detection engine is allowed to believe.
def test_prior_count_never_reports_unknown_as_new(store):
    store.ensure_channels(GUILD, [1], NOW)
    assert store.prior_count(GUILD, 77, established_at=25) is None  # scan not finished
    for i in range(30):
        store.record_live(GUILD, 1, BOUNDARY + 1 + i, 77)
    assert store.prior_count(GUILD, 77, established_at=25) == 30  # already proves established
    assert store.prior_count(GUILD, 78, established_at=25) is None


def test_apply_page_rejects_bad_input(store):
    store.ensure_channels(GUILD, [1], NOW)
    store.claim_next(GUILD)
    store.apply_page(GUILD, 1, {5: 1}, mid(3), False, NOW)
    with pytest.raises(ValueError):
        store.apply_page(GUILD, 1, {5: 1}, mid(3), False, NOW)  # does not advance
    with pytest.raises(ValueError):
        store.apply_page(GUILD, 2, {5: 1}, mid(9), False, NOW)  # not a registered channel
    store.apply_page(GUILD, 1, {}, mid(9), True, NOW)
    with pytest.raises(ValueError):
        store.apply_page(GUILD, 1, {5: 1}, mid(10), False, NOW)  # already finished
    assert store.finish_if_complete(GUILD, NOW)
    assert count_of(store, 5) == 1


def test_skip_reason_is_validated(store):
    store.ensure_channels(GUILD, [1], NOW)
    for bad in ["x'; DROP TABLE author_activity; --", "Upper", "", "a" * 41]:
        with pytest.raises(ValueError):
            store.mark_skipped(GUILD, 1, bad, NOW)
    store.mark_skipped(GUILD, 1, "no_access", NOW)
    assert store.progress(GUILD).skipped == 1


# Archived threads are not kept in memory, so they were once skipped. They are counted now, and the old skips get another turn.
async def test_channels_skipped_for_not_being_in_memory_are_counted_on_the_next_run(store):
    source = FakeSource({1: many([1], 5), 2: many([2], 7)}, blocked=set())
    first = scanner(store, source)
    await first.run(GUILD, NOW)
    # Pretend an earlier version had skipped channel 2 for not being found in memory.
    store._conn.execute("UPDATE scan_channels SET status = 'skipped', skip_reason = 'no_channel', cursor_id = NULL, counted = 0 WHERE channel_id = 2")
    store._conn.execute("UPDATE author_activity SET message_count = 0 WHERE user_id = 2")
    assert store.progress(GUILD).skipped == 1 and count_of(store, 2) == 0
    summary = await scanner(store, source).run(GUILD, NOW)
    assert summary.channels_done == 1 and summary.complete and count_of(store, 2) == 7
    assert store.is_complete(GUILD)


def test_requeueing_only_touches_the_one_reason_and_never_reopens_the_scan(store):
    store.ensure_channels(GUILD, [1, 2, 3], NOW)
    for channel, reason in ((1, "no_channel"), (2, "no_access"), (3, "gone")):
        store.claim_next(GUILD, [c for c in (1, 2, 3) if c != channel])
        store.mark_skipped(GUILD, channel, reason, NOW)
    assert store.finish_if_complete(GUILD, NOW) and store.is_complete(GUILD)
    assert store.requeue_skipped(GUILD, "no_channel") == 1
    assert store.is_complete(GUILD)  # detection keeps working while the thread is counted
    assert store.progress(GUILD).skipped == 2
    with pytest.raises(ValueError):
        store.requeue_skipped(GUILD, "Not Valid!")
