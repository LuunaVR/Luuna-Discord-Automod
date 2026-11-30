"""One time history scan that counts who posted, never what they posted.

The token is shared with other bots, so Discord's rate limits are shared too. The
scanner therefore works a few channels at a time and caps the overall request rate
instead of racing the API. A scan of a large server takes minutes, not seconds, which
is fine for a one time job.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from .activity import ActivityStore, ChannelScan

PAGE_SIZE = 100
MAX_ATTEMPTS = 3


class ScanBlocked(Exception):
    """The channel cannot be read (missing access or permissions). It is skipped, not retried."""

    def __init__(self, reason: str = "no_access") -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class PageMessage:
    id: int
    author_id: int
    counts: bool  # False for bots, webhooks and system messages


class HistorySource(Protocol):
    async def channels(self, guild_id: int) -> list[int]:
        """Channels and threads whose history could be read."""

    async def page(self, channel_id: int, before_id: int, limit: int) -> list[PageMessage]:
        """Up to ``limit`` messages older than ``before_id``, newest first."""


class RateLimiter:
    """Spaces requests at least ``1 / per_second`` apart across all workers."""

    def __init__(
        self,
        per_second: float,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if per_second <= 0:
            raise ValueError("per_second must be positive")
        self._interval = 1.0 / per_second
        self._monotonic = monotonic
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def wait(self) -> None:
        async with self._lock:
            now = self._monotonic()
            delay = self._next - now
            self._next = max(now, self._next) + self._interval
        if delay > 0:
            await self._sleep(delay)


@dataclass(slots=True)
class ScanSummary:
    channels_done: int = 0
    channels_skipped: int = 0
    channels_failed: int = 0
    messages_counted: int = 0
    complete: bool = False
    stopped: bool = False
    failures: list[str] = field(default_factory=list)


class HistoryScanner:
    def __init__(
        self,
        store: ActivityStore,
        source: HistorySource,
        *,
        max_concurrency: int = 2,
        requests_per_second: float = 4.0,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        backoff_seconds: float = 5.0,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        self._store = store
        self._source = source
        self._concurrency = max_concurrency
        self._limiter = limiter or RateLimiter(requests_per_second)
        self._sleep = sleep
        self._backoff = backoff_seconds

    async def run(
        self,
        guild_id: int,
        now: datetime,
        *,
        lookback_days: int = 365,
        should_stop: Callable[[], bool] = lambda: False,
    ) -> ScanSummary:
        """Scan every readable channel. Safe to call again: finished channels are not repeated."""
        summary = ScanSummary()
        self._store.ensure_channels(guild_id, await self._source.channels(guild_id), now, lookback_days)
        self._store.requeue_skipped(guild_id, "no_channel")  # archived threads once skipped for not being in memory
        claimed: set[int] = set()

        async def worker() -> None:
            while not should_stop():
                job = self._store.claim_next(guild_id, claimed)
                if job is None:
                    return
                claimed.add(job.channel_id)
                await self._scan_channel(job, now, summary, should_stop)

        await asyncio.gather(*(worker() for _ in range(self._concurrency)))
        summary.stopped = should_stop()
        summary.complete = self._store.finish_if_complete(guild_id, now)
        return summary

    async def _scan_channel(
        self, job: ChannelScan, now: datetime, summary: ScanSummary, should_stop: Callable[[], bool]
    ) -> None:
        before = job.cursor_id if job.cursor_id is not None else job.boundary_id + 1
        attempts = 0
        while not should_stop():
            await self._limiter.wait()
            try:
                page = await self._source.page(job.channel_id, before, PAGE_SIZE)
            except ScanBlocked as blocked:
                self._store.mark_skipped(job.guild_id, job.channel_id, blocked.reason, now)
                summary.channels_skipped += 1
                return
            except asyncio.CancelledError:
                self._store.release(job.guild_id, job.channel_id)
                raise
            except Exception as exc:  # transient: retry a few times, then leave the channel for the next run
                attempts += 1
                if attempts >= MAX_ATTEMPTS:
                    self._store.release(job.guild_id, job.channel_id)
                    summary.channels_failed += 1
                    summary.failures.append(f"{job.channel_id}:{type(exc).__name__}")
                    return
                await self._sleep(self._backoff * attempts)
                continue
            attempts = 0

            # Defensive: only messages strictly older than the cursor, never newer than the
            # boundary (live counting owns those) and never older than the cutoff. A source
            # that returns nothing new ends the channel instead of looping forever.
            fresh = [m for m in page if m.id < before]
            in_range = [m for m in fresh if job.cutoff_id <= m.id <= job.boundary_id]
            reached_cutoff = any(m.id < job.cutoff_id for m in fresh)
            counts = Counter(m.author_id for m in in_range if m.counts)
            finished = len(page) < PAGE_SIZE or reached_cutoff or not fresh
            oldest = min((m.id for m in fresh), default=None)
            self._store.apply_page(job.guild_id, job.channel_id, counts, oldest, finished, now)
            summary.messages_counted += sum(counts.values())
            if finished:
                summary.channels_done += 1
                return
            before = oldest if oldest is not None else before
        # Stopped on request: put it back so the next run resumes from the committed cursor.
        self._store.release(job.guild_id, job.channel_id)
