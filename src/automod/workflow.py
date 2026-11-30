"""Moderation workflow: from a detected message to a resolved case.

Design rules enforced here:

* A case is persisted before anything destructive happens, and nothing destructive
  happens unless the case can be logged to the moderation channel.
* Every Discord side effect is journaled first and its outcome recorded as succeeded,
  failed or uncertain. A case never claims something Discord did not confirm.
* The system never bans or kicks on its own. Those only happen through a moderator's
  review, after authority is checked against the moderator's own permissions.
* Only restrictions this system imposed are ever removed.
* Resolution is claimed with a compare and set, so concurrent submissions and external
  actions cannot both win.
"""

from __future__ import annotations

import logging
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from . import text as textlib
from .activity import ActivityStore
from .authority import ALLOWED, Decision, available_actions, can_perform, is_reviewer
from .breaker import CircuitBreaker
from .cases import CaseStore
from .config import ConfigStore, GuildConfig, render_template
from .detection import Detection, MessageContext, Outcome as DetectionOutcome, evaluate
from .exemptions import AuthorView, exempt_reason
from .models import Action, Case, CaseStatus, OpState, Recorded, ResolutionMethod, RestrictionState
from .snowflake import DISCORD_EPOCH_MS, snowflake_seconds
from .ports import Gateway, Health, MemberLookup, Outcome, Result

log = logging.getLogger("automod.workflow")

REASON_MAX = 500
STALLED_AFTER_SECONDS = 120
NO_ROLE = 0  # restrictions are Discord timeouts, which have no role to record
# The reasons sent to Discord end up in the audit log, and other bots may pass them on to the person. So they are
# plain words, never name a case, a moderator or a rule, and stay short.
REASON_MAX_WORDS = 14
REMOVAL_REASON = "Unsolicited advertising"  # for anything not listed below, such as a rule added later
REMOVAL_REASONS = {
    "strong_commission_ad": "Advertising art commissions here without permission",
    "moderate_commission_ad": "Advertising art commissions here without permission",
    "newcomer_commission_talk": "Advertising art commissions here without permission",
    "newcomer_art_promotion": "Unsolicited self-promotion of artwork or services",
    "newcomer_showcase_post": "Unsolicited self-promotion of your own artwork",
    "newcomer_image_post": "Suspected spam: first message was only an image",
}
TIMEOUT_REASON = "Under review by moderators"
REVIEW_DONE_REASON = "Review finished"


def removal_reason(case: Case) -> str:
    """What Discord is told when a case ends in a kick or ban, chosen from what was detected."""
    return REMOVAL_REASONS.get(case.rule, REMOVAL_REASON)
SECONDS_PER_DAY = 86400
BAN_DELETE_SECONDS = 7 * SECONDS_PER_DAY  # the most Discord will remove when banning
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".avif", ".heic")


def is_image(content_type: str | None, filename: str | None) -> bool:
    return bool((content_type or "").lower().startswith("image/") or (filename or "").lower().endswith(IMAGE_EXTENSIONS))


def count_images(attachments: Any) -> int:
    """Image attachments in stored metadata (dicts with name and content_type)."""
    return sum(1 for a in attachments if is_image(a.get("content_type"), a.get("name")))


class _OpenHealth:
    def monitoring_active(self, guild_id: int) -> bool:
        return True

    def destructive_allowed(self, guild_id: int) -> bool:
        return True


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    guild_id: int
    channel_id: int
    message_id: int
    author: AuthorView
    content: str
    attachments: tuple[dict[str, Any], ...] = ()
    account_created_at: int | None = None  # unix seconds
    joined_at: int | None = None  # unix seconds
    is_edit: bool = False
    parent_channel_id: int | None = None
    display_name: str = ""


RESCAN_HOURS = 24
RESCAN_COOLDOWN_SECONDS = 60
RESCAN_KEPT = 50  # candidates kept in a report, which the screen shows only the first few of
RESCAN_REPORT_MAX = 20  # reports one rescan posts to moderators, so a wide rule can never flood them
RESCAN_LOGGED_MISSES = 40  # image posts by newcomers that did not match, written to the log for each rescan


@dataclass(frozen=True, slots=True)
class RescanCandidate:
    user_id: int
    channel_id: int
    message_id: int
    rule: str
    suggested: str
    factors: tuple[str, ...]
    content: str
    live: bool = True  # False when it is not reported yet, because live reports for it are off
    reported: bool = False  # a case was created and posted to the moderators by this rescan


@dataclass(frozen=True, slots=True)
class RescanReport:
    """What a rescan of recent messages found, and how many of those it reported. It never deletes, mutes or bans."""

    messages: int = 0
    channels: int = 0
    already_reported: int = 0
    candidates: tuple[RescanCandidate, ...] = ()
    stopped_early: bool = False
    problem: str = ""  # set when nothing was scanned
    exempt: int = 0  # messages from staff, bots, allowed people and exempt channels
    unknown_history: int = 0  # messages from people whose earlier activity is not known yet
    showcase_channels: int = 0  # how many Art Showcase Channels are set
    reported: int = 0  # cases this rescan created and posted to the moderators


@dataclass(frozen=True, slots=True)
class ReviewOutcome:
    status: str  # resolved, invalid, forbidden, conflict, failed, uncertain, missing
    message: str  # private text for the reviewing moderator, never internal error text
    case: Case | None = None


@dataclass(frozen=True, slots=True)
class OpenReview:
    allowed: bool
    message: str = ""
    actions: tuple[Action, ...] = ()
    recommended: Action | None = None


class _StepFailed(Exception):
    pass


class _StepUncertain(Exception):
    pass


def describe_initial_actions(actions: list[dict[str, Any]]) -> str | None:
    """Plain statement of what was actually done automatically, or None if nothing was attempted."""
    if not actions:
        return None
    state = {a["action"]: a["state"] for a in actions if a.get("action") in ("delete_message", "mute")}
    if state.get("delete_message") == "succeeded" and state.get("mute") in ("succeeded", "retained"):
        return "Deleted message and muted user."
    parts = []
    delete = state.get("delete_message")
    if delete == "succeeded":
        parts.append("Deleted message.")
    elif delete == "failed":
        parts.append("Message deletion failed.")
    elif delete == "uncertain":
        parts.append("Message deletion could not be confirmed.")
    mute = state.get("mute")
    if mute in ("succeeded", "retained"):
        parts.append("Muted user.")
    elif mute == "preexisting":
        parts.append("User was already muted.")
    elif mute == "failed":
        parts.append("Mute failed.")
    elif mute == "uncertain":
        parts.append("Mute could not be confirmed.")
    elif mute == "pending_rejoin":
        parts.append("Mute will apply if the user returns.")
    if not parts and any(a.get("action") == "skipped" for a in actions):
        return "No automatic action was taken."
    return " ".join(parts) or None


class ModerationService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        gateway: Gateway,
        *,
        own_user_id: int,
        health: Health | None = None,
        stopped: Callable[[], bool] = lambda: False,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cases = CaseStore(conn)
        self.configs = ConfigStore(conn)
        self.activity = ActivityStore(conn)
        self.breaker = CircuitBreaker(conn)
        self.gateway = gateway
        self.own_user_id = own_user_id
        self.health: Health = health or _OpenHealth()
        self._stopped = stopped
        self._clock = clock
        self._rescanning: set[int] = set()
        self._last_rescan: dict[int, int] = {}

    def now(self) -> int:
        return int(self._clock())

    # Journaled Discord calls.
    async def _op(self, case: Case, kind: str, call: Callable[[], Awaitable[Result]]) -> Result:
        op = self.cases.begin_op(case.guild_id, case.case_id, kind, "", self.now())
        try:
            result = await call()
        except Exception as exc:  # a gateway failure must never escape half recorded
            log.warning("operation %s failed for case %s/%s: %s", kind, case.guild_id, case.case_id, type(exc).__name__)
            result = Result(Outcome.UNCERTAIN, type(exc).__name__)
        state = {Outcome.OK: OpState.SUCCEEDED, Outcome.FAILED: OpState.FAILED, Outcome.UNCERTAIN: OpState.UNCERTAIN}[result.outcome]
        self.cases.finish_op(op, state, result.detail, self.now())
        return result

    # Detection of new messages.
    def note_message(self, guild_id: int, user_id: int, channel_id: int, message_id: int) -> None:
        """Remember every message from someone with an open case, so a kick or ban can remove them."""
        case = self.cases.open_case_for_user(guild_id, user_id)
        if case is not None:
            self.cases.track_message(guild_id, case.case_id, channel_id, message_id)

    async def _remove_messages(self, case: Case) -> dict[str, int]:
        """Delete the messages known to belong to this person. Failures are counted but never block the action."""
        deleted = failed = limited = 0
        pending = self.cases.unremoved_messages(case.guild_id, case.case_id)
        for index, (channel_id, message_id) in enumerate(pending):
            if "delete_message" in await self.gateway.throttle_status(case.guild_id):
                limited = len(pending) - index  # the rest waits for the limit to clear, see reconcile()
                break
            result = await self._op(
                case, "delete_message", lambda c=channel_id, m=message_id: self.gateway.delete_message(case.guild_id, c, m)
            )
            if result.ok:
                deleted += 1
                self.cases.mark_removed(case.guild_id, case.case_id, message_id)
            else:
                failed += 1
        detail = {"deleted": deleted, "failed": failed, **({"limited": limited} if limited else {})}
        self.cases.add_event(case.guild_id, case.case_id, "messages_removed", detail, self.now())
        self.cases.add_event(
            case.guild_id, case.case_id, "messages_removal_incomplete" if limited else "messages_removal_complete", {}, self.now()
        )
        return {"deleted": deleted, "failed": failed, "limited": limited}

    @staticmethod
    def _context(msg: IncomingMessage, cfg: GuildConfig, prior: int | None, now: int, *, preview: bool = False) -> MessageContext:
        """What the rule engine is told about a message. Live judging and a rescan both use this, so they always agree."""
        in_channel = msg.channel_id in cfg.showcase_channel_ids or msg.parent_channel_id in cfg.showcase_channel_ids
        showcase = in_channel and (cfg.showcase_live or preview)  # a rescan can always preview what the setting would find
        return MessageContext(
            content=msg.content,
            account_age_days=None if msg.account_created_at is None else max(0, now - msg.account_created_at) / SECONDS_PER_DAY,
            joined_age_hours=None if msg.joined_at is None else max(0, now - msg.joined_at) / 3600,
            prior_message_count=prior,
            is_edit=msg.is_edit,
            image_count=count_images(msg.attachments),
            display_name=msg.display_name,
            in_showcase_channel=showcase,
        )

    async def rescan_recent(self, guild_id: int, *, hours: int = RESCAN_HOURS) -> RescanReport:
        """Judge the last day of messages again with today's rules, and report what is new to the moderators.

        Each new find becomes a case and a review post, like a live report, but a rescan never deletes, mutes or
        bans anyone, whatever the automatic action setting says. Messages that already belong to a case, and people
        who already have an open case, are counted but not reported again.
        """
        cfg = self.configs.get(guild_id)
        if cfg is None or cfg.missing_required():
            return RescanReport(problem="Finish the configuration first.")
        if self._stopped():
            return RescanReport(problem="The Emergency Stop is on.")
        if not self.health.monitoring_active(guild_id):
            return RescanReport(problem="Monitoring is not active yet. Run Recheck first.")
        if guild_id in self._rescanning:
            return RescanReport(problem="A rescan is already running.")
        wait = RESCAN_COOLDOWN_SECONDS - (self.now() - self._last_rescan.get(guild_id, -RESCAN_COOLDOWN_SECONDS))
        if wait > 0:
            return RescanReport(problem=f"A rescan just finished. Try again in {wait} seconds.")
        self._rescanning.add(guild_id)
        try:
            return await self._rescan(guild_id, cfg, hours)
        finally:
            self._rescanning.discard(guild_id)
            self._last_rescan[guild_id] = self.now()

    async def _rescan(self, guild_id: int, cfg: GuildConfig, hours: int) -> RescanReport:
        now = self.now()
        since = now - hours * 3600
        owner_id = await self.gateway.owner_id(guild_id) or 0
        reported = self.cases.reported_since(guild_id, max(0, since * 1000 - DISCORD_EPOCH_MS) << 22)
        busy_users = self.cases.open_case_user_ids(guild_id)

        messages: list[IncomingMessage] = []
        channels = 0
        stopped_early = False
        for channel_id in await self.gateway.text_channel_ids(guild_id):
            batch = await self.gateway.messages_since(guild_id, channel_id, since)
            if batch is None:
                stopped_early = True  # a limit or Discord said wait, so what was read so far is still reported
                break
            channels += 1
            messages.extend(batch)

        # Counts include the messages being judged, so each message is judged as it was when it was sent.
        newer: dict[int, list[int]] = {}
        for msg in messages:
            newer.setdefault(msg.author.user_id, []).append(msg.message_id)
        found: list[tuple[IncomingMessage, int | None, Any, bool]] = []  # message, earlier count, detection, reportable
        already = exempt = unknown = unmatched_logged = 0
        users_listed: set[int] = set()
        for msg in sorted(messages, key=lambda m: m.message_id, reverse=True):
            if exempt_reason(msg.author, msg.channel_id, cfg, owner_id=owner_id, own_user_id=self.own_user_id,
                             parent_channel_id=msg.parent_channel_id):
                exempt += 1
                continue
            known = self.activity.prior_count(guild_id, msg.author.user_id, cfg.detection.established_message_count)
            if known is None:
                unknown += 1  # not known yet, which never makes anyone a newcomer
                continue
            from_here = sum(1 for other in newer[msg.author.user_id] if other >= msg.message_id)
            ctx = self._context(msg, cfg, max(0, known - from_here), now, preview=True)
            detection = evaluate(ctx, cfg.detection, automatic_allowed=False)
            if detection is None:
                newcomer = ctx.prior_message_count is not None and ctx.prior_message_count < cfg.detection.established_message_count
                if ctx.image_count and newcomer and unmatched_logged < RESCAN_LOGGED_MISSES:
                    unmatched_logged += 1  # why a newcomer's image post was not matched, with no message text or names
                    log.info(
                        "rescan no match: guild=%s channel=%s message=%s user=%s earlier=%s images=%s in_showcase=%s "
                        "stylized_name=%s text_chars=%s",
                        guild_id, msg.channel_id, msg.message_id, msg.author.user_id, ctx.prior_message_count, ctx.image_count,
                        ctx.in_showcase_channel, textlib.has_stylized_name(msg.display_name), len(msg.content),
                    )
                continue
            if (msg.channel_id, msg.message_id) in reported or msg.author.user_id in busy_users:
                already += 1
                continue
            if msg.author.user_id in users_listed:
                continue  # one report per person, for their most recent message
            users_listed.add(msg.author.user_id)
            found.append((msg, ctx.prior_message_count, detection, cfg.showcase_live or detection.rule != "newcomer_showcase_post"))

        # Oldest first, so the moderators see the cases in the order the messages were sent. A report is never automatic:
        # the detections above were judged with automatic actions off, so only the review message is posted.
        posted: set[int] = set()
        for msg, prior, detection, reportable in reversed(found):
            if not reportable or len(posted) >= RESCAN_REPORT_MAX or self._stopped():
                continue
            recorded = await self._persist_and_post(msg, cfg, prior, detection, now)
            if recorded is not None and recorded.outcome == "created":
                posted.add(msg.message_id)
        candidates = [
            RescanCandidate(
                msg.author.user_id, msg.channel_id, msg.message_id, detection.rule, detection.suggested_action.value,
                tuple(f.label for f in detection.factors), msg.content, live=reportable, reported=msg.message_id in posted,
            )
            for msg, _, detection, reportable in found[:RESCAN_KEPT]
        ]
        report = RescanReport(len(messages), channels, already, tuple(candidates), stopped_early, exempt=exempt,
                              unknown_history=unknown, showcase_channels=len(cfg.showcase_channel_ids), reported=len(posted))
        log.info(
            "rescan: guild=%s hours=%s messages=%s channels=%s exempt=%s unknown_history=%s already_reported=%s "
            "candidates=%s reported=%s showcase_channels=%s showcase_live=%s stopped_early=%s",
            guild_id, hours, len(messages), channels, exempt, unknown, already, len(candidates), len(posted),
            len(cfg.showcase_channel_ids), cfg.showcase_live, stopped_early,
        )
        return report

    async def handle_message(self, msg: IncomingMessage) -> Recorded | None:
        if self._stopped():
            return None  # the emergency stop: nothing is judged, recorded, deleted, or posted
        cfg = self.configs.get(msg.guild_id)
        if cfg is None or cfg.missing_required() or not self.health.monitoring_active(msg.guild_id):
            return None
        owner_id = await self.gateway.owner_id(msg.guild_id)
        if exempt_reason(
            msg.author, msg.channel_id, cfg, owner_id=owner_id or 0, own_user_id=self.own_user_id,
            parent_channel_id=msg.parent_channel_id,
        ):
            return None

        now = self.now()
        prior = self.activity.prior_count(msg.guild_id, msg.author.user_id, cfg.detection.established_message_count)
        ctx = self._context(msg, cfg, prior, now)
        allowed = self.health.destructive_allowed(msg.guild_id) and not self.breaker.is_open(msg.guild_id)
        detection = evaluate(ctx, cfg.detection, automatic_allowed=allowed)
        if detection is None:
            return None

        return await self._persist_and_post(msg, cfg, prior, detection, now, ctx=ctx, count_toward_breaker=True)

    async def _persist_and_post(self, msg: IncomingMessage, cfg: GuildConfig, prior: int | None, detection: Detection, now: int,
                                *, ctx: MessageContext | None = None, count_toward_breaker: bool = False) -> Recorded | None:
        """Save the case for a detection and post it to the moderators. A live message and a rescan both end up here."""
        try:
            if count_toward_breaker and ctx is not None and self.cases.open_case_for_user(msg.guild_id, msg.author.user_id) is None:
                state = self.breaker.record_flag(msg.guild_id, msg.author.user_id, now)
                if state.is_open:
                    if detection.automatic_actions:
                        detection = evaluate(ctx, cfg.detection, automatic_allowed=False) or detection
                    if self.breaker.mark_owner_notified(msg.guild_id, now):
                        await self.gateway.notify_owner(
                            msg.guild_id, "circuit_breaker",
                            f"Automatic moderation is paused: {state.reason}. Use Recheck in the AutoMod panel after reviewing.",
                        )
            recorded = self.cases.record_detection(
                guild_id=msg.guild_id, user_id=msg.author.user_id, channel_id=msg.channel_id,
                message_id=msg.message_id, detection=detection, content=msg.content,
                attachments=list(msg.attachments), account_created_at=msg.account_created_at,
                joined_at=msg.joined_at, known_message_count=prior, now=now,
            )
        except sqlite3.Error as exc:
            # Fail safe: with no durable case there are no destructive actions.
            log.error("could not persist detection for guild %s: %s", msg.guild_id, type(exc).__name__)
            return None

        if recorded.outcome == "duplicate":
            return recorded
        if recorded.outcome == "created":
            self.cases.schedule_reminders(msg.guild_id, recorded.case.case_id, now, cfg.reminder_offsets)
        await self._intervene(recorded, detection, msg, cfg)
        return recorded

    async def _intervene(self, recorded: Recorded, detection: Detection, msg: IncomingMessage, cfg: GuildConfig) -> None:
        case = recorded.case
        actions = list(case.initial_actions)
        if detection.outcome is DetectionOutcome.INTERVENE and detection.automatic_actions:
            check = await self.gateway.can_act(msg.guild_id, msg.channel_id, cfg.log_channel_id or 0)
            if not (check.can_log and check.can_delete):
                reason = "logging_unavailable" if not check.can_log else "missing_permission"
                actions.append({"action": "skipped", "reason": reason})
                log.warning("automatic action skipped for case %s/%s: %s", case.guild_id, case.case_id, reason)
            else:
                deleted = await self._op(
                    case, "delete_message",
                    lambda: self.gateway.delete_message(msg.guild_id, msg.channel_id, msg.message_id),
                )
                actions.append({"action": "delete_message", "state": _state_word(deleted)})
                if "mute" in detection.automatic_actions:
                    if check.can_mute:
                        actions.append({"action": "mute", "state": await self._ensure_mute(case, cfg)})
                    else:
                        actions.append({"action": "skipped", "reason": "missing_permission"})
            self.cases.record_initial_actions(case.guild_id, case.case_id, actions)

        case = self.cases.get(case.guild_id, case.case_id) or case
        if recorded.outcome == "created" or case.review_message_id is None:
            await self._post_review(case)
        else:
            await self.gateway.update_review(case)

    async def _post_review(self, case: Case) -> None:
        result, message_id = await self.gateway.post_review(case, ping=True)
        if result.ok and message_id is not None:
            cfg = self.configs.get(case.guild_id)
            self.cases.set_review_message(case.guild_id, case.case_id, cfg.log_channel_id if cfg else 0, message_id)
        else:
            # Retried by reconcile(). Nothing destructive depends on this succeeding a second time.
            self.cases.add_event(case.guild_id, case.case_id, "review_post_failed", {"outcome": result.outcome.value}, self.now())

    async def _ensure_mute(self, case: Case, cfg: GuildConfig) -> str:
        """Time the person out, or keep a timeout we already hold. Returns the word recorded for the case."""
        role = NO_ROLE  # a timeout has no role, the restriction record just notes that we hold one
        now = self.now()
        existing = self.cases.restriction(case.guild_id, case.case_id)
        if existing and existing[1] in (RestrictionState.APPLIED, RestrictionState.PREEXISTING):
            return "retained" if existing[1] is RestrictionState.APPLIED else "preexisting"
        lookup = await self.gateway.get_member(case.guild_id, case.user_id)
        if lookup.status == "absent":
            self.cases.set_restriction(case.guild_id, case.case_id, role, RestrictionState.INTENDED, now)
            return "pending_rejoin"
        if lookup.view is not None and lookup.view.timed_out:
            self.cases.set_restriction(case.guild_id, case.case_id, role, RestrictionState.PREEXISTING, now)
            return "preexisting"
        result = await self._op(
            case, "add_mute",
            lambda: self.gateway.timeout_member(case.guild_id, case.user_id, TIMEOUT_REASON),
        )
        state = {Outcome.OK: RestrictionState.APPLIED, Outcome.FAILED: RestrictionState.FAILED,
                 Outcome.UNCERTAIN: RestrictionState.UNCERTAIN}[result.outcome]
        self.cases.set_restriction(case.guild_id, case.case_id, role, state, self.now())
        return _state_word(result)

    # Review interface.
    async def open_review(self, guild_id: int, case_id: int, reviewer_id: int) -> OpenReview:
        """Authorization for opening the Review modal. Checked again on submit."""
        case = self.cases.get(guild_id, case_id)
        cfg = self.configs.get(guild_id)
        if case is None or cfg is None:
            return OpenReview(False, "This case could not be found.")
        if case.status is CaseStatus.RESOLVED:
            return OpenReview(False, "This case has already been resolved.")
        if case.status is CaseStatus.RESOLVING:
            return OpenReview(False, "This case is being resolved by another moderator.")
        reviewer = await self.gateway.get_member(guild_id, reviewer_id)
        if reviewer.view is None or not is_reviewer(reviewer.view, cfg):
            return OpenReview(False, "You do not have permission to review this case.")
        # Only offer what the moderator may do AND what the bot is actually able to do right now.
        capable: set[Action] = set()  # a test case never touches Discord, so nothing the bot lacks matters
        if not case.is_test:
            capable = await self._bot_capabilities(case, cfg) | self._paused_actions(await self.gateway.throttle_status(guild_id))
        actions = tuple(a for a in available_actions(reviewer.view, cfg) if a not in capable)
        recommended = case.suggested_action if case.suggested_action in actions else None
        return OpenReview(True, "", actions, recommended)

    async def send_test_case(self, guild_id: int, user_id: int, content: str) -> tuple[bool, str]:
        """Post a real review for someone who is not in the server, to see the whole flow.

        The person must have left or been banned, so no member can be affected. Resolving the case
        takes no action and sends no message to anyone. Account age comes from the user id itself.
        """
        cfg = self.configs.get(guild_id)
        if cfg is None or cfg.missing_required():
            return False, "Finish the configuration first."
        if user_id in (await self.gateway.owner_id(guild_id), self.own_user_id):
            return False, "Choose someone else."
        lookup = await self.gateway.get_member(guild_id, user_id)
        if lookup.status == "present":
            return False, "That person is in the server. Use someone who was banned or has left, so a test can never reach a member."
        if lookup.status == "unknown":
            return False, "Discord did not answer. Try again in a moment."
        if self.cases.open_case_for_user(guild_id, user_id) is not None:
            return False, "That person already has an open case."
        now = self.now()
        created = snowflake_seconds(user_id)
        prior = self.activity.prior_count(guild_id, user_id, cfg.detection.established_message_count)
        ctx = MessageContext(
            content=content, account_age_days=max(0, now - created) / SECONDS_PER_DAY, joined_age_hours=None,
            prior_message_count=prior,
        )
        detection = evaluate(ctx, cfg.detection, automatic_allowed=False)
        if detection is None:
            return False, "That message would not be flagged."
        message_id = (((now * 1000) - DISCORD_EPOCH_MS) << 22) | secrets.randbits(22)  # a made up id, unique in this channel
        try:
            recorded = self.cases.record_detection(
                guild_id=guild_id, user_id=user_id, channel_id=cfg.log_channel_id or 0, message_id=message_id,
                detection=detection, content=content, attachments=[], account_created_at=created, joined_at=None,
                known_message_count=prior, now=now, is_test=True,
            )
        except sqlite3.Error as exc:
            log.error("could not persist test case for guild %s: %s", guild_id, type(exc).__name__)
            return False, "The test case could not be saved."
        self.cases.add_event(guild_id, recorded.case.case_id, "test_case", {}, now)
        await self._post_review(recorded.case)
        posted = (self.cases.get(guild_id, recorded.case.case_id) or recorded.case).review_message_id is not None
        return posted, ("Sent to the moderation logs channel." if posted
                        else "Saved, but posting to the logs channel failed. It will be retried shortly.")

    async def _bot_capabilities(self, case: Case, cfg: GuildConfig) -> set[Action]:
        """Actions the bot's own permissions currently rule out. Checked fresh each time, never cached."""
        check = await self.gateway.can_act(case.guild_id, case.channel_id, cfg.log_channel_id or 0)
        missing: set[Action] = set()
        if not check.can_ban:
            missing.add(Action.BAN)
        if not check.can_kick:
            missing.add(Action.KICK)
        if not check.can_mute:
            missing.add(Action.MUTE)
        return missing

    @staticmethod
    def _paused_actions(waits: dict[str, int]) -> set[Action]:
        """Actions currently paused by a rate limit."""
        paused: set[Action] = set()
        if "ban" in waits:
            paused.add(Action.BAN)
        if "kick" in waits:
            paused.add(Action.KICK)
        if "role_change" in waits:
            paused.add(Action.MUTE)
        return paused

    async def can_view_details(self, guild_id: int, user_id: int) -> bool:
        """Details are only for authorized moderators, before and after resolution."""
        cfg = self.configs.get(guild_id)
        lookup = await self.gateway.get_member(guild_id, user_id)
        return cfg is not None and lookup.view is not None and is_reviewer(lookup.view, cfg)

    async def submit_review(
        self, guild_id: int, case_id: int, reviewer_id: int, action_value: str, reason: str | None
    ) -> ReviewOutcome:
        case = self.cases.get(guild_id, case_id)
        cfg = self.configs.get(guild_id)
        if case is None or cfg is None:
            return ReviewOutcome("missing", "This case could not be found.")
        if case.status is not CaseStatus.PENDING:
            msg = "This case has already been resolved." if case.status is CaseStatus.RESOLVED else \
                "This case is being resolved by another moderator."
            return ReviewOutcome("conflict", msg, case)

        # Validate everything before touching Discord or claiming the case.
        try:
            action = Action(action_value)
        except ValueError:
            return ReviewOutcome("invalid", "Select an action from the list.", case)
        clean_reason = textlib.sanitize_plain(reason or "") or None
        if clean_reason is not None and len(clean_reason) > REASON_MAX:
            return ReviewOutcome("invalid", f"The reason must be {REASON_MAX} characters or fewer.", case)
        if action is not case.suggested_action and clean_reason is None:
            return ReviewOutcome("invalid", "Provide a reason when choosing an action other than the recommended one.", case)

        reviewer = await self.gateway.get_member(guild_id, reviewer_id)
        target = await self.gateway.get_member(guild_id, case.user_id)
        owner_id = await self.gateway.owner_id(guild_id)
        if reviewer.view is None:
            return ReviewOutcome("forbidden", "You do not have permission to review this case.", case)
        protected = bool(
            target.view
            and (
                (cfg.moderator_role_id in target.view.role_ids)
                or (target.view.role_ids & cfg.exempt_role_ids)
                or target.view.administrator
            )
        )
        if case.is_test:
            decision = ALLOWED if action in available_actions(reviewer.view, cfg) else Decision(
                False, "You do not have permission to perform that action.")
        else:
            decision = can_perform(
                action, reviewer.view, cfg, target=target.view, target_is_owner=case.user_id == owner_id,
                target_protected=protected,
            )
        if not decision.allowed:
            # Another moderator may have resolved the case while this one was being checked, which
            # can also change the target (for example they were just banned). Report that instead.
            latest = self.cases.get(guild_id, case_id)
            if latest is not None and latest.status is not CaseStatus.PENDING:
                return ReviewOutcome("conflict", "This case is already being resolved.", latest)
            return ReviewOutcome("forbidden", decision.reason, case)

        now = self.now()
        # A rate limit is checked before anything else is done, so nobody is told about an action that cannot happen.
        waits = {} if case.is_test else await self.gateway.throttle_status(guild_id)
        if action in self._paused_actions(waits):
            key = {Action.BAN: "ban", Action.KICK: "kick", Action.MUTE: "role_change"}[action]
            minutes = max(1, -(-waits[key] // 60))
            label = {"ban": "ban", "kick": "kick", "role_change": "mute"}[key]
            return ReviewOutcome(
                "failed",
                f"The {label} limit was reached, which protects the server. Try again in about {minutes} minute"
                f"{'s' if minutes != 1 else ''}.",
                case,
            )
        # The bot must be able to do it too. Rejected before the case is claimed, so nothing changes.
        if not case.is_test and action in await self._bot_capabilities(case, cfg):
            needed = {Action.BAN: "Ban Members", Action.KICK: "Kick Members", Action.MUTE: "Timeout Members"}[action]
            return ReviewOutcome(
                "failed",
                f"The bot cannot do that right now because it is missing {needed}. Choose another action, or ask the server owner to fix it.",
                case,
            )
        if not self.cases.claim_resolution(guild_id, case_id, reviewer_id, action, clean_reason, now):
            return ReviewOutcome("conflict", "This case is already being resolved.", self.cases.get(guild_id, case_id))

        notification: dict[str, Any] | None = None
        try:
            notification = {"state": "test"} if case.is_test else await self._execute(case, action, reviewer_id, cfg, target)
        except _StepFailed as exc:
            self.cases.abort_resolution(guild_id, case_id)
            self.cases.add_event(guild_id, case_id, "resolution_failed", {"step": str(exc), "action": action.value}, self.now())
            return ReviewOutcome("failed", f"Discord did not complete the action ({exc}). The case is still pending, you can review it again.", case)
        except _StepUncertain as exc:
            self.cases.add_event(guild_id, case_id, "resolution_uncertain", {"step": str(exc), "action": action.value}, self.now())
            return ReviewOutcome("uncertain", "Discord did not confirm the action. The case will be reconciled automatically.", case)
        except Exception as exc:
            log.error("unexpected error resolving case %s/%s: %s", guild_id, case_id, type(exc).__name__)
            self.cases.add_event(guild_id, case_id, "resolution_error", {"type": type(exc).__name__}, self.now())
            return ReviewOutcome("uncertain", "Something went wrong. The case will be reconciled automatically.", case)

        self.cases.finalize_resolution(
            guild_id, case_id, action_taken=action, method=ResolutionMethod.REVIEW.value, resolved_by=reviewer_id,
            reason=clean_reason, notification=notification, now=self.now(),
        )
        resolved = self.cases.get(guild_id, case_id)
        assert resolved is not None
        await self._refresh_review(resolved)
        return ReviewOutcome("resolved", f"Resolved as {action.value}.", resolved)

    async def _execute(
        self, case: Case, action: Action, reviewer_id: int, cfg: GuildConfig, target: MemberLookup
    ) -> dict[str, Any]:
        notification: dict[str, Any] = {"state": "not_sent"}
        if action is Action.BAN:
            notification = await self._notify(case, "ban", cfg)
            result = await self._op(
                case, "ban", lambda: self.gateway.ban(case.guild_id, case.user_id, removal_reason(case), BAN_DELETE_SECONDS)
            )
            _require(result, "ban")
            await self._remove_messages(case)  # also covers anything older than Discord's own seven day removal
        elif action is Action.KICK:
            notification = await self._notify(case, "kick", cfg)
            result = await self._op(case, "kick", lambda: self.gateway.kick(case.guild_id, case.user_id, removal_reason(case)))
            _require(result, "kick")
            await self._remove_messages(case)
        elif action is Action.MUTE:
            word = await self._ensure_mute(case, cfg)
            if word in ("failed", "uncertain"):
                raise (_StepFailed if word == "failed" else _StepUncertain)("mute")
            notification = await self._notify(case, "mute", cfg) if word in ("applied", "succeeded") else {"state": "not_sent"}
        else:
            await self._remove_our_restriction(case, cfg, target)
            if action is Action.WARN:
                notification = await self._notify(case, "warn", cfg)
            elif action is Action.FALSE_POSITIVE:
                # Only tell someone they were flagged by mistake if the flag actually affected them.
                touched = any(
                    a.get("action") in ("delete_message", "mute") and a.get("state") in ("succeeded", "retained")
                    for a in case.initial_actions
                )
                if touched:
                    notification = await self._notify(case, "false_positive", cfg)
        return notification

    async def _notify(self, case: Case, kind: str, cfg: GuildConfig) -> dict[str, Any]:
        if not cfg.template_enabled.get(kind):
            return {"state": "disabled", "kind": kind}
        server = textlib.escape_inline(await self.gateway.guild_name(case.guild_id), 100)
        text = render_template(cfg.templates[kind], server)
        result = await self._op(case, f"dm_{kind}", lambda: self.gateway.send_dm(case.user_id, text))
        state = {Outcome.OK: "delivered", Outcome.FAILED: "failed", Outcome.UNCERTAIN: "unknown"}[result.outcome]
        return {"state": state, "kind": kind}

    async def _remove_our_restriction(self, case: Case, cfg: GuildConfig, target: MemberLookup) -> None:
        """Remove the mute only if this system applied it. Other restrictions are never touched."""
        existing = self.cases.restriction(case.guild_id, case.case_id)
        if existing is None or existing[1] not in (RestrictionState.APPLIED, RestrictionState.UNCERTAIN, RestrictionState.INTENDED):
            return
        role = existing[0]
        now = self.now()
        if target.status == "absent":
            self.cases.set_restriction(case.guild_id, case.case_id, role, RestrictionState.REMOVED, now)
            return
        if target.view is not None and not target.view.timed_out:
            self.cases.set_restriction(case.guild_id, case.case_id, role, RestrictionState.REMOVED, now)
            return
        result = await self._op(
            case, "remove_mute", lambda: self.gateway.clear_timeout(case.guild_id, case.user_id, REVIEW_DONE_REASON)
        )
        if result.ok:
            self.cases.set_restriction(case.guild_id, case.case_id, role, RestrictionState.REMOVED, self.now())
        else:
            raise (_StepFailed if result.outcome is Outcome.FAILED else _StepUncertain)("removing the restriction")

    async def _refresh_review(self, case: Case) -> None:
        result = await self.gateway.update_review(case)
        if not result.ok:
            self.cases.add_event(case.guild_id, case.case_id, "review_update_failed", {"outcome": result.outcome.value}, self.now())

    # Actions that happened outside the review interface.
    async def on_external_ban(self, guild_id: int, user_id: int, *, moderator_id: int | None, reason: str | None) -> bool:
        return await self._external(guild_id, user_id, Action.BAN, moderator_id, reason)

    async def on_external_kick(self, guild_id: int, user_id: int, *, moderator_id: int | None, reason: str | None) -> bool:
        return await self._external(guild_id, user_id, Action.KICK, moderator_id, reason)

    async def _external(self, guild_id: int, user_id: int, action: Action, moderator_id: int | None, reason: str | None) -> bool:
        case = self.cases.open_case_for_user(guild_id, user_id)
        if case is None:
            return False
        if case.status is CaseStatus.RESOLVING:
            if case.claimed_action is action:
                return False  # the event our own action caused
            self.cases.add_event(guild_id, case.case_id, "external_conflict", {"action": action.value}, self.now())
            return False
        clean = textlib.sanitize_plain(reason or "")[:REASON_MAX] or None
        won = self.cases.resolve_external(
            guild_id, case.case_id, action_taken=action, resolved_by=moderator_id, reason=clean,
            method=ResolutionMethod.EXTERNAL.value, now=self.now(),
        )
        if not won:
            return False
        self.cases.add_event(guild_id, case.case_id, "external_action", {"action": action.value, "attributed": moderator_id is not None}, self.now())
        resolved = self.cases.get(guild_id, case.case_id)
        if resolved is not None:
            await self._refresh_review(resolved)
        return True

    async def on_member_join(self, guild_id: int, user_id: int) -> None:
        """Reapply a restriction we imposed if the user left and came back while the case is open."""
        if self.configs.get(guild_id) is None:
            return
        for case_id, role_id in self.cases.users_with_applied_restriction(guild_id, user_id):
            case = self.cases.get(guild_id, case_id)
            if case is None:
                continue
            result = await self._op(
                case, "reapply_mute",
                lambda: self.gateway.timeout_member(guild_id, user_id, TIMEOUT_REASON),
            )
            state = RestrictionState.APPLIED if result.ok else (
                RestrictionState.FAILED if result.outcome is Outcome.FAILED else RestrictionState.UNCERTAIN)
            self.cases.set_restriction(guild_id, case_id, role_id, state, self.now())
            self.cases.add_event(guild_id, case_id, "rejoined", {"mute": result.outcome.value}, self.now())

    async def on_mute_removed(self, guild_id: int, user_id: int) -> None:
        """A moderator removed the restriction by hand. Record it, keep the case pending, never reapply."""
        case = self.cases.open_case_for_user(guild_id, user_id)
        if case is None or case.status is not CaseStatus.PENDING:
            return
        existing = self.cases.restriction(guild_id, case.case_id)
        if existing and existing[1] in (RestrictionState.APPLIED, RestrictionState.UNCERTAIN):
            self.cases.set_restriction(guild_id, case.case_id, existing[0], RestrictionState.REMOVED, self.now())
            self.cases.add_event(guild_id, case.case_id, "restriction_removed_externally", {}, self.now())

    # Reminders and recovery.
    async def send_due_reminders(self) -> int:
        sent = 0
        for guild_id, case_id, slot in self.cases.due_reminders(self.now()):
            case = self.cases.get(guild_id, case_id)
            if case is None or not self.cases.claim_reminder(guild_id, case_id, slot, self.now()):
                continue
            result = await self.gateway.post_reminder(case, slot)
            if result.ok:
                sent += 1
            else:
                self.cases.add_event(guild_id, case_id, "reminder_failed", {"slot": slot}, self.now())
        return sent

    async def reconcile(self) -> dict[str, int]:
        """Settle anything a crash or an uncertain Discord response left unfinished."""
        summary = {"finalized": 0, "reopened": 0, "reposted": 0, "restrictions": 0, "cleanups": 0}
        for case in self.cases.stalled_resolutions(self.now() - STALLED_AFTER_SECONDS):
            action = case.claimed_action
            done: bool | None
            if action is Action.BAN:
                done = await self.gateway.is_banned(case.guild_id, case.user_id)
            elif action is Action.KICK:
                lookup = await self.gateway.get_member(case.guild_id, case.user_id)
                done = None if lookup.status == "unknown" else lookup.status == "absent"
            else:
                done = False  # roles and messages are idempotent, so let the moderator retry
            if done is None:
                continue
            if done and action is not None:
                self.cases.finalize_resolution(
                    case.guild_id, case.case_id, action_taken=action, method=ResolutionMethod.REVIEW.value,
                    resolved_by=case.claimed_by, reason=case.claimed_reason, notification=None, now=self.now(),
                )
                resolved = self.cases.get(case.guild_id, case.case_id)
                if resolved is not None:
                    await self._refresh_review(resolved)
                summary["finalized"] += 1
            else:
                self.cases.abort_resolution(case.guild_id, case.case_id)
                summary["reopened"] += 1
        for guild_id in self.configs.guild_ids():
            for case in self.cases.list_open(guild_id):
                if case.review_message_id is None and "post" not in await self.gateway.throttle_status(guild_id):
                    await self._post_review(case)
                    summary["reposted"] += 1
                restriction = self.cases.restriction(guild_id, case.case_id)
                if restriction and restriction[1] is RestrictionState.UNCERTAIN:
                    lookup = await self.gateway.get_member(guild_id, case.user_id)
                    if lookup.status == "present" and lookup.view is not None:
                        state = RestrictionState.APPLIED if lookup.view.timed_out else RestrictionState.FAILED
                        self.cases.set_restriction(guild_id, case.case_id, restriction[0], state, self.now())
                        summary["restrictions"] += 1
        # Finish removing a kicked or banned person's messages if a limit cut it short earlier.
        for guild_id, case_id in self.cases.incomplete_cleanups():
            case = self.cases.get(guild_id, case_id)
            if case is not None:
                await self._remove_messages(case)
                summary["cleanups"] += 1
        return summary


def _state_word(result: Result) -> str:
    return {Outcome.OK: "succeeded", Outcome.FAILED: "failed", Outcome.UNCERTAIN: "uncertain"}[result.outcome]


def _require(result: Result, step: str) -> None:
    if result.outcome is Outcome.FAILED:
        raise _StepFailed(step)
    if result.outcome is Outcome.UNCERTAIN:
        raise _StepUncertain(step)
