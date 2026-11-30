"""Explainable art commission spam detection.

Rules are conditions over which kinds of evidence are present, not weighted
word scores. Every factor and phrase reported was actually matched, and the
explanation is assembled from templates and those matches only.

No network access, no external services, no language models.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Final

from . import text as textlib

RULES_VERSION: Final = "1"
CATEGORY: Final = "art_commission_spam"

MAX_PHRASES: Final = 8
AUTOMATIC_ACTIONS: Final = {"none": (), "delete": ("delete",), "delete_and_mute": ("delete", "mute")}
IMAGE_ONLY_MAX_TEXT: Final = 15  # characters of caption that still count as "only an image"
MAX_PHRASE_LENGTH: Final = 80


class Outcome(str, Enum):
    REVIEW = "review"
    INTERVENE = "intervene"


class SuggestedAction(str, Enum):
    BAN = "BAN"
    KICK = "KICK"
    MUTE = "MUTE"
    WARN = "WARN"


@dataclass(frozen=True, slots=True)
class DetectionSettings:
    """Per server detection settings.

    Whether a user is a newcomer depends on engagement, never on account age: a
    user with fewer than ``established_message_count`` known prior messages in the
    server is a newcomer. Account and join age are recorded as context only.
    """

    recent_account_days: float = 30
    recent_join_hours: float = 48
    established_message_count: int = 25
    # Newcomers whose account is at least this old get a KICK suggestion instead of BAN.
    kick_suggestion_account_days: float = 60
    monitor_edits: bool = True
    monitor_established: bool = True
    # What happens straight away to a message where a newcomer clearly offers commissions
    # (their own, as the seller). One of AUTOMATIC_ACTIONS. Moderators are alerted either way.
    # Someone saying they commissioned something may just be showing it off, so that is never deleted.
    automatic_action: str = "delete"


@dataclass(frozen=True, slots=True)
class MessageContext:
    content: str
    account_age_days: float | None = None
    joined_age_hours: float | None = None
    # Messages this user sent in the server before this one, from the history scan
    # plus live counting. None means unknown (scan not finished), which is not the
    # same as zero and never makes someone a newcomer.
    prior_message_count: int | None = None
    is_edit: bool = False
    # Number of image attachments on the message. An image with no text as someone's first
    # message is reported for review, because that is how some promotion avoids saying anything.
    image_count: int = 0
    # The display name the author shows in the server, and whether the message is in a channel the owner set
    # aside for people to show their own art. Both only support a decision and never make one alone.
    display_name: str = ""
    in_showcase_channel: bool = False


@dataclass(frozen=True, slots=True)
class Factor:
    id: str
    label: str
    kind: str  # context, content, mitigating, informational


@dataclass(frozen=True, slots=True)
class Detection:
    category: str
    rule: str
    outcome: Outcome
    suggested_action: SuggestedAction
    automatic_actions: tuple[str, ...]
    factors: tuple[Factor, ...]
    matched_phrases: tuple[str, ...]
    explanation: str
    rules_version: str = RULES_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "rule": self.rule,
            "outcome": self.outcome.value,
            "suggested_action": self.suggested_action.value,
            "automatic_actions": list(self.automatic_actions),
            "factors": [{"id": f.id, "label": f.label, "kind": f.kind} for f in self.factors],
            "matched_phrases": list(self.matched_phrases),
            "explanation": self.explanation,
            "rules_version": self.rules_version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Detection":
        """Rebuild a stored detection exactly as it was recorded, without re-evaluating rules."""
        return cls(
            category=data["category"],
            rule=data["rule"],
            outcome=Outcome(data["outcome"]),
            suggested_action=SuggestedAction(data["suggested_action"]),
            automatic_actions=tuple(data["automatic_actions"]),
            factors=tuple(Factor(f["id"], f["label"], f["kind"]) for f in data["factors"]),
            matched_phrases=tuple(data["matched_phrases"]),
            explanation=data["explanation"],
            rules_version=data["rules_version"],
        )


# Phrase tables. Every pattern is bounded and has no nested quantifiers, and input
# is length capped by normalization, so matching cost stays small and predictable.
_ASSET = (
    r"\b(?:vtubers?|vtubing|vtube|live ?2d|pngtubers?|commissions?|comms?)\b",
    r"\b(?:models?|rigs?|rigging|avatars?|emotes?|emojis?|overlays?|logos?|banners?|sub badges?|chibis?|"
    r"illustrations?|character designs?|pfps?|artworks?|art|drawings?|sketch(?:es)?|portraits?)\b",
)

_OFFER = (
    r"\bcommissions?\s+(?:are\s+)?(?:now\s+)?(?:open|available|opened)\b",
    r"\b(?:open|opening|taking|accepting|offering|now offering|currently offering)\s+(?:for\s+)?(?:\w+\s+){0,2}commissions?\b",
    r"\b(?:commission|comm|comms)\s+slots?\b",
    r"\bslots?\s+(?:are\s+)?(?:open|available|filling|left)\b",
    r"\b(?:book|books|booking|reserve|grab|claim|secure)\s+(?:your|a|my|the|an|one|their)\s+(?:\w+\s+){0,3}(?:slots?|spots?|commissions?)\b",
    r"\bcustom(?:ized|ised)?\s+(?:[\w,'-]+\s+){0,3}(?:vtuber models?|models?|art|artwork|emotes?|overlays?|avatars?|illustrations?|logos?)\b",
    r"\b(?:i|we)\s+(?:can\s+|will\s+|do\s+|also\s+)?(?:draw|design|create|make|sell)\s+(?:\w+\s+){0,3}(?:commissions?|for you)\b",
    r"\bavailable\s+for\s+(?:hire|commissions?)\b|\bhire me\b",
    r"\bmy\s+(?:prices|rates|portfolio|commission slots)\b",
)

_PROMO = (
    r"\b(?:discounts?|discounted|special offers?|special deals?|limited[- ]time|sale|promo(?:tion)?|black friday|"
    r"cyber monday|flash sale|early bird|half price)\b",
    r"\b\d{1,2}\s?%\s?off\b",
)

_PRICING = (
    r"[$€£]\s?\d{1,5}(?:[.,]\d{1,2})?",
    r"\b\d{1,5}\s?(?:usd|eur|gbp|dollars?|euros?)\b",
    r"\b(?:price list|prices?|pricing|affordable|cheap(?:est)?|budget[- ]friendly|starting (?:at|from)|paypal)\b",
)

_DM = (
    r"\b(?:dm|dms|pm|pms|message|msg|inbox|contact|hmu)\s+(?:me|us)\b",
    r"\b(?:send|shoot|drop)\s+(?:me|us)\s+(?:a\s+)?(?:dm|pm|message|msg)\b",
    r"\b(?:dms?|pms?)\s+(?:are\s+)?(?:open|welcome)\b",
    r"\bdm\s+(?:for|to)\s+(?:\w+\s+){0,3}(?:info|details|prices?|pricing|commissions?|book|booking|slot|quote)\b",
)

# Rhetorical solicitation aimed at the reader, not a first person request.
_PROMPT = (
    r"(?:^|[.!?\n]\s*)(?:looking for|in need of|need|want|searching for)\s+(?:an?|some|your|new)\s+"
    r"(?:[\w,'-]+\s+){0,6}?(?:vtuber models?|models?|avatars?|emotes?|overlays?|logos?|art(?:work)?|illustrations?|designs?)\b",
    r"\b(?:do|would|did)\s+you\s+(?:need|want)\s+(?:an?\s+|some\s+)?(?:\w+\s+){0,3}(?:art|artwork|emotes?|overlays?|avatars?|models?)\b",
    r"\b(?:bring|turn)\s+(?:your|ur)\s+(?:\w+\s+){0,3}(?:to life|into reality)\b",
)

# Wording that suggests the author is not selling.
_REQUEST = (
    r"\b(?:i|we)(?:'m| am|'d| would)?\s+(?:\w+\s+){0,2}(?:looking for|looking to|want to|wanna|need to|trying to|planning to|hoping to)\s+"
    r"(?:\w+\s+){0,2}(?:commission|hire|find|get|buy)\b",
    r"\b(?:who|anyone|anybody|someone|somebody)\s+(?:\w+\s+){0,2}?(?:know|knows|recommend|can|could|does|do)\b[^.\n?]{0,40}\b(?:draw|artists?|commission)\b",
    r"\bdo you know\b[^.\n?]{0,40}\b(?:artists?|draw)\b",
    r"\b(?:any|some)\s+(?:suggestions?|recommendations?|recs)\b",
    r"\b(?:for|fits?|suits?)\s+my\s+(?:\w+\s+){0,2}(?:stream|channel|oc|character|game|project|server|brand|style)\b",
    r"\b(?:recommend|recommendations? for|know of|knows)\s+(?:an?\s+)?(?:\w+\s+){0,3}artists?\b",
    r"\b(?:i(?:'ll| will)? pay|paying|willing to pay|my budget|can pay)\b",
    r"\b(?:are|is|when|will|do you|does|did)\b[^.!\n?]{0,30}\b(?:commissions?|comms?|slots?)\b[^.!\n?]{0,30}\?",
)

_DISCUSSION = (
    r"\b(?:i|we)\s+(?:just\s+)?(?:got|received|finished|had|commissioned|bought|ordered)\b[^.\n]{0,30}\b"
    r"(?:commission|model|emotes?|art|avatar|overlay)",
    r"\b(?:my|our)\s+(?:new\s+)?(?:commission|model|avatar|emotes?|overlay)\s+(?:is|are|was|were|came|just)\b",
    r"\bcommissioned\s+(?:by|from|through)\b",
    r"\b(?:art|model|design|emotes?)\s+(?:by|from)\s+@?\w",
    r"\bthanks?(?:\s+you)?(?:\s+so\s+much)?\s+to\b",
)

# A newcomer presenting their own artwork. This is how promotion tiptoes around never
# saying "commissions open", and it is only acted on for newcomers.
_SHOWCASE = (
    r"\b(?:i|i've|ive)\s+(?:just\s+)?(?:drew|made|created|designed|painted|finished|illustrated|sketched)\b",
    r"\b(?:my|our)\s+(?:(?:new|latest|recent|first|older|old|earlier|previous|other|favou?rite)\s+)?(?:art|artwork|drawings?|illustrations?|pieces?|work|designs?|oc|ocs|characters?|emotes?|models?|commissions?|portfolio|style)\b",
    r"\b(?:one|some|a few)\s+of\s+my\s+(?:\w+\s+)?(?:art|artworks?|pieces?|works?|drawings?|illustrations?|designs?|paintings?|characters?)\b",
    r"\b(?:check out|check|see|view|visit|look at)\s+(?:out\s+)?my\b",
    r"\b(?:new|latest|recent|fresh)\s+(?:art|artwork|drawing|illustration|piece|commission|design)\b",
    r"\bart\s+(?:by me|i made|i drew)\b",
)

# Pointers that send readers to a profile or external page.
_POINTER = (
    r"\blink\s+in\s+(?:my\s+)?(?:bio|profile)\b",
    r"\b(?:in|on|from|at)\s+my\s+(?:bio|profile|about me|page)\b",
    r"\bcheck\s+(?:out\s+)?my\s+(?:bio|profile|page|pinned|socials?|links?|linktree|carrd|twitter|instagram|portfolio|website)\b",
    r"\b(?:follow|add|find|visit)\s+(?:me|my)\b[^.\n]{0,20}\b(?:on|at)\b",
    r"\b(?:linktr\.ee|carrd\.co|ko-fi\.com|patreon\.com|etsy\.com|gumroad\.com|fiverr\.com|vgen\.co|bsky\.app|twitter\.com|x\.com|instagram\.com)/",
)

_REPORT = (
    r"(?<!not )(?<!n't )\b(?:spam|spammer|spammers|spamming|scam|scammer|scammers)\b",
    r"\b(?:reported|reporting|report (?:this|them|him|her)|ban (?:this|them|him|her))\b",
    r"\b(?:dm'?d me|dmed me|sent me (?:this|a dm)|got this dm|is this legit|look at this)\b",
)

_COMPILED = {
    name: tuple(re.compile(p) for p in patterns)
    for name, patterns in {
        "asset": _ASSET,
        "offer": _OFFER,
        "promo": _PROMO,
        "pricing": _PRICING,
        "dm": _DM,
        "prompt": _PROMPT,
        "showcase": _SHOWCASE,
        "pointer": _POINTER,
        "request": _REQUEST,
        "discussion": _DISCUSSION,
        "report": _REPORT,
    }.items()
}

_FENCED = re.compile(r"```.*?```", re.S)
_SPACED_LETTERS = re.compile(r"\b(?:[a-z][ .\-_]){2,}[a-z]\b")
_LEET = re.compile(r"(?<=[a-z])[01345@$]+(?=[a-z])")
_LEET_MAP = {"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "@": "a", "$": "s"}

_LABELS = {
    "image_only": "Image only, with no text.",
    "recent_account": "Recently created Discord account.",
    "recent_join": "Recently joined the server.",
    "first_message": "First message in the server.",
    "early_message": "Few previous messages in the server.",
    "asset": "Art or VTuber services mentioned.",
    "offer": "Art commission solicitation.",
    "promo": "Promotional offers and discounts.",
    "pricing": "Pricing information.",
    "dm": "Direct message solicitation.",
    "prompt": "Questions asking whether readers need artwork.",
    "showcase": "Presents their own artwork.",
    "pointer": "Points readers to a profile or external page.",
    "mitigating": "Wording that suggests reporting, requesting, or discussing artwork.",
    "stylized": "Stylized Unicode text.",
    "stylized_name": "Stylized display name.",
    "showcase_channel": "Posted in an art showcase channel.",
    "image": "Includes an image.",
}


def _split_quoted(normalized: str) -> tuple[str, bool]:
    """Return the text without fenced blocks and quoted lines, and whether anything was removed."""
    without_fences = _FENCED.sub(" ", normalized)
    kept = [line for line in without_fences.split("\n") if not line.lstrip().startswith(">")]
    unquoted = "\n".join(kept).strip()
    return unquoted, unquoted != normalized.strip()


def _judged_body(normalized: str) -> str:
    """Pick the text to judge.

    Quoted text is only set aside when the author's own words show they are reporting
    or asking about it. Otherwise a spammer could hide a whole advertisement inside
    a blockquote, so the full text is judged.
    """
    unquoted, had_quote = _split_quoted(normalized)
    if had_quote and any(p.search(unquoted) for p in _COMPILED["report"]):
        return unquoted
    return normalized


def _variants(body: str) -> list[str]:
    """The text plus defanged views that undo spaced letters and digit substitutions."""
    body = body.replace("’", "'")
    spaced = _SPACED_LETTERS.sub(lambda m: re.sub(r"[ .\-_]", "", m.group()), body)
    leet = _LEET.sub(lambda m: "".join(_LEET_MAP[c] for c in m.group()), body)
    return [body] + [v for v in (spaced, leet) if v != body]


# Phrases added from the maintainer console. They are plain words and spaces, escaped and matched whole, never
# regular expressions, so they cannot cause slow matching. "allow" phrases stop a message from being judged at all.
CUSTOM_CATEGORIES: Final = ("offer", "promo", "pricing", "dm", "prompt", "showcase", "pointer", "asset",
                            "request", "discussion", "report", "allow")
MAX_CUSTOM_PHRASES: Final = 100
_custom: dict[str, tuple[re.Pattern[str], ...]] = {}


def validate_phrase(phrase: str) -> str | None:
    """Why a phrase is not acceptable, or None. Phrases are short plain text."""
    cleaned = " ".join(textlib.normalize_for_detection(phrase).split())
    if not 2 <= len(cleaned) <= 60:
        return "A phrase must be between 2 and 60 characters."
    if len(cleaned.split()) > 8:
        return "A phrase can have at most 8 words."
    if not any(ch.isalnum() for ch in cleaned):
        return "A phrase needs at least one letter or number."
    return None


def normalize_phrase(phrase: str) -> str:
    return " ".join(textlib.normalize_for_detection(phrase).split())


def _compile_phrase(phrase: str) -> re.Pattern[str]:
    words = normalize_phrase(phrase).split()
    return re.compile(r"(?<!\w)" + r"\s+".join(re.escape(w) for w in words) + r"(?!\w)")


def set_custom_phrases(by_category: dict[str, list[str]]) -> None:
    """Replace the live custom phrases. Swapped in one step, so a message is never judged on a half applied set."""
    global _custom
    compiled: dict[str, tuple[re.Pattern[str], ...]] = {}
    for category, phrases in by_category.items():
        if category not in CUSTOM_CATEGORIES:
            raise ValueError("unknown category")
        valid = [p for p in dict.fromkeys(normalize_phrase(p) for p in phrases) if validate_phrase(p) is None]
        compiled[category] = tuple(_compile_phrase(p) for p in valid[:MAX_CUSTOM_PHRASES])
    _custom = compiled


def custom_phrase_count() -> dict[str, int]:
    return {category: len(patterns) for category, patterns in _custom.items() if patterns}


def _collect(variants: list[str]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {name: [] for name in (*_COMPILED, "allow")}
    for view in variants:
        for name in found:
            for pattern in (*_COMPILED.get(name, ()), *_custom.get(name, ())):
                for match in pattern.finditer(view):
                    phrase = " ".join(match.group().split()).strip(" .,!?:;")
                    if phrase and phrase not in found[name]:
                        found[name].append(phrase[:MAX_PHRASE_LENGTH])
    return found


def _join(parts: list[str]) -> str:
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def _explain(present: set[str], *, mitigated: bool) -> str:
    if "offer" in present and ({"pricing", "promo"} & present):
        subject = "The user advertised paid art commissions"
    elif "offer" in present:
        subject = "The user solicited art commissions"
    elif "showcase_channel" in present:
        subject = "The user posted an image of their own work in an art showcase channel"
    elif {"showcase", "pointer"} & present:
        subject = "The user promoted their own artwork"
    else:
        subject = "The user promoted art services"
    if "first_message" in present:
        subject += " in their first message"
    elif "early_message" in present:
        subject += " with little previous activity in the server"
    if "recent_join" in present:
        subject += " shortly after joining"
    sentence = subject + "."
    contributors = []
    if "recent_account" in present:
        contributors.append("recently created account")
    if "promo" in present:
        contributors.append("promotional offers")
    if "pricing" in present:
        contributors.append("pricing")
    if "dm" in present:
        contributors.append("requests for direct messages")
    if "prompt" in present:
        contributors.append("questions aimed at readers")
    if "showcase" in present:
        contributors.append("presentation of their own artwork")
    if "pointer" in present:
        contributors.append("pointers to a profile or external page")
    if "stylized_name" in present:
        contributors.append("stylized display name")
    if contributors:
        sentence += f" Their {_join(contributors)} contributed to the detection."
    if mitigated:
        sentence += " The message also contained wording that suggests reporting, requesting, or discussing artwork."
    return sentence


def _image_post_detection(ctx: MessageContext, cfg: DetectionSettings) -> Detection:
    """A first message that is only an image. Always review only, never deleted automatically."""
    recent_account = ctx.account_age_days is not None and ctx.account_age_days < cfg.recent_account_days
    recent_join = ctx.joined_age_hours is not None and ctx.joined_age_hours < cfg.recent_join_hours
    older_account = ctx.account_age_days is not None and ctx.account_age_days >= cfg.kick_suggestion_account_days
    factors = []
    if recent_account:
        factors.append(Factor("recent_account", _LABELS["recent_account"], "context"))
    if recent_join:
        factors.append(Factor("recent_join", _LABELS["recent_join"], "context"))
    factors.append(Factor("first_message", _LABELS["first_message"], "context"))
    factors.append(Factor("image_only", _LABELS["image_only"], "content"))
    sentence = "The user's first message in the server was only an image"
    if recent_join:
        sentence += ", sent shortly after joining"
    sentence += "."
    if recent_account:
        sentence += " Their recently created account contributed to the detection."
    return Detection(
        category=CATEGORY,
        rule="newcomer_image_post",
        outcome=Outcome.REVIEW,
        suggested_action=SuggestedAction.KICK if older_account else SuggestedAction.BAN,
        automatic_actions=(),
        factors=tuple(factors),
        matched_phrases=(),
        explanation=sentence,
    )


def evaluate(
    ctx: MessageContext,
    cfg: DetectionSettings | None = None,
    *,
    automatic_allowed: bool = True,
) -> Detection | None:
    """Judge one message. Returns None when nothing actionable was found.

    ``automatic_allowed`` is controlled by server health and circuit breakers. When
    False, a clear advertisement is still reported but only for moderator review.
    """
    cfg = cfg or DetectionSettings()
    if ctx.is_edit and not cfg.monitor_edits:
        return None

    normalized = textlib.normalize_for_detection(ctx.content)
    if ctx.image_count > 0 and not ctx.is_edit and ctx.prior_message_count == 0 and len(normalized) <= IMAGE_ONLY_MAX_TEXT:
        return _image_post_detection(ctx, cfg)
    body = _judged_body(normalized)
    if not body:
        return None
    found = _collect(_variants(body))
    if found["allow"]:
        return None  # a phrase the maintainer marked as fine for this server

    classes = {
        name for name in ("offer", "promo", "pricing", "dm", "prompt", "showcase", "pointer") if found[name]
    }
    asset = bool(found["asset"]) or "offer" in classes
    sells = "offer" in classes
    extras = classes & {"promo", "pricing", "dm"}

    prior = ctx.prior_message_count
    established = prior is not None and prior >= cfg.established_message_count
    newcomer = prior is not None and prior < cfg.established_message_count
    if established and not cfg.monitor_established:
        return None

    strong = asset and sells and len(extras) >= 2
    moderate = asset and (
        (sells and len(extras) >= 1) or ("prompt" in classes and bool(classes & {"dm", "promo"}))
    )
    # Newcomers are held to a stricter standard: any commission talk, or presenting
    # their own art and pointing readers elsewhere, is reported for review.
    newcomer_talk = newcomer and sells
    newcomer_promo = newcomer and asset and bool(classes & {"showcase", "pointer"})
    # A first message that shows an image in an art showcase channel, in the voice of someone presenting their own
    # work, or under a stylized display name. Review only: it is never deleted automatically.
    fancy_name = textlib.has_stylized_name(ctx.display_name)
    showcase_post = (
        newcomer and prior == 0 and ctx.in_showcase_channel and ctx.image_count > 0 and not ctx.is_edit
        and (bool(found["showcase"]) or fancy_name)
    )
    if strong:
        rule = "strong_commission_ad"
    elif moderate:
        rule = "moderate_commission_ad"
    elif newcomer_talk:
        rule = "newcomer_commission_talk"
    elif newcomer_promo:
        rule = "newcomer_art_promotion"
    elif showcase_post:
        rule = "newcomer_showcase_post"
    else:
        return None
    # Established members are only reported for a clear, strong advertisement.
    if established and not strong:
        return None

    requesting = bool(found["request"])
    if requesting and not sells:
        return None
    # Saying "I just finished my art" is exactly what a newcomer promoting their work says,
    # so discussion wording does not excuse a newcomer art promotion.
    discussing = bool(found["discussion"]) and rule not in ("newcomer_art_promotion", "newcomer_showcase_post")
    mitigated = requesting or discussing or bool(found["report"])
    if mitigated and not strong:
        return None

    recent_account = ctx.account_age_days is not None and ctx.account_age_days < cfg.recent_account_days
    recent_join = ctx.joined_age_hours is not None and ctx.joined_age_hours < cfg.recent_join_hours
    first = prior == 0
    early = newcomer and not first

    # Only a newcomer clearly offering commissions is acted on automatically, and only if the server allows it.
    automatic = AUTOMATIC_ACTIONS.get(cfg.automatic_action, ()) if (sells and newcomer and not mitigated and automatic_allowed) else ()
    intervene = bool(automatic)
    if newcomer and not mitigated:
        # An unknown account age is treated as not old, so it keeps the stricter suggestion.
        older_account = (
            ctx.account_age_days is not None and ctx.account_age_days >= cfg.kick_suggestion_account_days
        )
        suggested = SuggestedAction.KICK if older_account else SuggestedAction.BAN
    else:
        suggested = SuggestedAction.WARN

    present = set(classes)
    if asset:
        present.add("asset")
    if rule == "newcomer_showcase_post":
        present |= {"showcase_channel", "image"}
    if fancy_name:
        present.add("stylized_name")
    present |= {
        key
        for key, on in (
            ("recent_account", recent_account),
            ("recent_join", recent_join),
            ("first_message", first),
            ("early_message", early),
        )
        if on
    }

    order = ("recent_account", "recent_join", "first_message", "early_message", "showcase_channel", "asset",
             "offer", "promo", "pricing", "dm", "prompt", "showcase", "pointer", "image")
    kinds = {key: "context" for key in order[:5]} | {key: "content" for key in order[5:]}
    factors = [Factor(key, _LABELS[key], kinds[key]) for key in order if key in present]
    if mitigated:
        factors.append(Factor("mitigating", _LABELS["mitigating"], "mitigating"))
    # Stylized text is shown for moderator context. Alone it never decides anything.
    if textlib.has_stylized_unicode(ctx.content):
        factors.append(Factor("stylized", _LABELS["stylized"], "informational"))
    if fancy_name:
        factors.append(Factor("stylized_name", _LABELS["stylized_name"], "informational"))

    # Interleave classes so one noisy class cannot crowd the others out of the stored list.
    phrases: list[str] = []
    columns = [found[name] for name in ("offer", "promo", "pricing", "dm", "prompt", "showcase", "pointer")]
    for rank in range(max(map(len, columns), default=0)):
        for column in columns:
            if rank < len(column) and column[rank] not in phrases:
                phrases.append(column[rank])
    phrases = phrases[:MAX_PHRASES]

    return Detection(
        category=CATEGORY,
        rule=rule,
        outcome=Outcome.INTERVENE if intervene else Outcome.REVIEW,
        suggested_action=suggested,
        automatic_actions=automatic,
        factors=tuple(factors),
        matched_phrases=tuple(phrases),
        explanation=_explain(present, mitigated=mitigated),
    )


@dataclass(frozen=True, slots=True)
class SimulationInput:
    message: str
    account_age_days: float
    days_since_joining: float
    previous_messages: int


@dataclass(slots=True)
class SimulationParse:
    value: SimulationInput | None = None
    errors: list[str] = field(default_factory=list)


def parse_simulation_inputs(message: str, account_age: str, days_joined: str, previous: str) -> SimulationParse:
    """Validate Test modal fields. Nothing here touches Discord or the database."""
    result = SimulationParse()
    if not message.strip():
        result.errors.append("Enter a sample message.")
    elif len(message) > 4000:
        result.errors.append("The sample message must be 4000 characters or fewer.")

    def number(raw: str, label: str, upper: float, integer: bool = False) -> float | None:
        raw = raw.strip()
        if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,3})?", raw) or (integer and "." in raw):
            result.errors.append(f"{label} must be a non negative {'whole ' if integer else ''}number.")
            return None
        value = float(raw)
        if value > upper:
            result.errors.append(f"{label} must be {upper:g} or less.")
            return None
        return value

    age = number(account_age, "Account Age (Days)", 10000)
    joined = number(days_joined, "Days Since Joining", 10000)
    prior = number(previous, "Previous Messages", 1_000_000, integer=True)
    if not result.errors and age is not None and joined is not None and prior is not None:
        result.value = SimulationInput(message, age, joined, int(prior))
    return result


def simulate(sim: SimulationInput, cfg: DetectionSettings | None = None) -> Detection | None:
    """Run the production engine on simulated inputs. Pure function, no side effects."""
    return evaluate(
        MessageContext(
            content=sim.message,
            account_age_days=sim.account_age_days,
            joined_age_hours=sim.days_since_joining * 24,
            prior_message_count=sim.previous_messages,
        ),
        cfg,
    )
