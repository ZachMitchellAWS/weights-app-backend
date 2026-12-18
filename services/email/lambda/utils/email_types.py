"""The email type registry — and the categories a user can unsubscribe from.

A queued task carries a TYPE and nothing else. Subject, template, category and precondition are
all resolved here at send time, exactly as `notification_types.py` does for push:

  * Editing a subject changes what ALREADY-QUEUED emails will say.
  * A queued email can decide not to send. `precondition` runs immediately before delivery —
    an email nudging someone to do a thing they have since done is worse than silence.

ADDING AN EMAIL. Upload its template to the templates bucket (`email-templates/<name>.html`,
then `make upload-email-templates-<env>`), add an entry to REGISTRY, and — if it belongs in a
lifecycle sequence — add it to SERIES. The queue, the sender and the unsubscribe path are all
type-agnostic.

CATEGORIES ARE WHAT A USER UNSUBSCRIBES FROM, not types. A user opts out of "Training tips", not
out of "day-3-bench-email". Every content type names one; the preferences page lists them, in
this order. `transactional` is not a category a user can leave: account email (password reset)
always sends, and carries no unsubscribe footer. Adding a category is one entry in
CATEGORIES — the website page renders whatever the API returns.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TRANSACTIONAL = "transactional"

# Ordered: the preferences page shows them in this order.
CATEGORIES: dict[str, dict[str, str]] = {
    "training_tips": {
        "name": "Training tips",
        "description": "How to get more out of your training and the app.",
    },
    "product_news": {
        "name": "Product news and offers",
        "description": "New features, and the occasional offer.",
    },
}

# Token value meaning "every content category". Not a category itself.
ALL = "all"


@dataclass
class RenderContext:
    """Everything a type may look at. Deliberately small; widen it (and the stack's read
    grants) only when a type actually needs more.

    `user_properties` is `{}` for a user without a row — every predicate must treat absence as
    "not yet done" rather than crashing.
    """
    user_id: str | None
    user: dict
    user_properties: dict
    # Asked lazily, through `is_premium()`: an entitlement query on every send would be wasted on
    # the types that do not care.
    premium_lookup: Callable[[], bool] = lambda: False
    _premium: bool | None = None
    # Also lazy: only welcome-premium needs the member's first grant.
    first_grant_lookup: Callable[[], str | None] = lambda: None

    def is_premium(self) -> bool:
        if self._premium is None:
            self._premium = bool(self.premium_lookup())
        return self._premium


def _always(_: RenderContext) -> bool:
    return True


@dataclass
class EmailType:
    key: str
    subject: str
    # S3 key in the templates bucket, without `.html`.
    template: str
    category: str
    precondition: Callable[[RenderContext], bool] = _always
    # Picks the template at send time, when one email type has more than one design. None means
    # always `template`. The welcome uses it to choose its price by the user's first app version.
    template_for: Callable[[RenderContext], str] | None = None
    # Values for `{{VARS}}` in the template, computed at send time. A task's own `variables`
    # (hand-loaded one-offs) are applied on top.
    variables: Callable[[RenderContext], dict[str, str]] = field(default=lambda ctx: {})
    # Env var holding the SES configuration set name. The two transactional emails keep their
    # own sets (and their CloudWatch history); every content category shares one, so metrics
    # for all marketing mail sit together.
    config_set_env: str = "CONTENT_CONFIG_SET"
    # Never sent in production — for exercising the content path on staging.
    staging_only: bool = False

    @property
    def is_transactional(self) -> bool:
        return self.category == TRANSACTIONAL

    def template_name(self, ctx: "RenderContext") -> str:
        return self.template_for(ctx) if self.template_for else self.template


# --------------------------------------------------------------------------- app versions
# 1.2.2 is the release that sells the intro price at $49.99 (it was $59.99). Emails that quote the
# new price go only to accounts that started on it, so the email never names a price their app
# does not show. Mirrors the iOS `SubscriptionConfig.yearlyPromoProductId` switch.
PRICE_4999_VERSION = (1, 2, 2)


def parse_version(raw: object) -> tuple[int, ...] | None:
    """`"1.2.2"` -> (1, 2, 2). None for anything missing or not dotted integers."""
    if not raw:
        return None
    try:
        return tuple(int(part) for part in str(raw).strip().split("."))
    except ValueError:
        return None


def first_version_at_least(ctx: RenderContext, minimum: tuple[int, ...]) -> bool:
    """Whether the account's FIRST app version (`firstAppVersion`, written once by auth at
    registration — before the sign-up series is queued) is at least `minimum`. A missing or
    unreadable version counts as older: those are the oldest accounts."""
    version = parse_version(ctx.user_properties.get("firstAppVersion"))
    if version is None:
        return False
    width = max(len(version), len(minimum))
    pad = lambda v: v + (0,) * (width - len(v))  # noqa: E731
    return pad(version) >= pad(minimum)


def on_4999_price(ctx: RenderContext) -> bool:
    return first_version_at_least(ctx, PRICE_4999_VERSION)


# --------------------------------------------------------------------------- welcome
# The intro price window, mirrored from iOS `IntroOfferService.window`: 72 hours from the
# account's `createdDatetime`. If the app's window ever changes, change this with it, or the email
# will promise a date the paywall does not honour.
INTRO_WINDOW = timedelta(hours=72)
# Used when the user has no `timezone` yet (it syncs after sign-up, so a 5-minute-old account may
# not have one). The same guess `scripts/schedule_tier_nudges.py` makes.
DEFAULT_TIMEZONE = "America/New_York"


def intro_deadline_text(created: str | None, tz_name: str | None,
                        now: datetime | None = None) -> str:
    """The last day of the intro price, as "Sun, Dec 13", in the user's own timezone.

    Falls back to three days from `now` if the creation time is missing or unreadable — for a
    welcome email sent minutes after sign-up, those are the same day.
    """
    anchor = None
    if created:
        try:
            anchor = datetime.fromisoformat(created.replace("Z", "+00:00"))
            if anchor.tzinfo is None:
                anchor = anchor.replace(tzinfo=timezone.utc)  # stored as naive UTC
        except ValueError:
            anchor = None
    if anchor is None:
        anchor = now or datetime.now(timezone.utc)
    try:
        tz = ZoneInfo(tz_name or DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    deadline = (anchor + INTRO_WINDOW).astimezone(tz)
    return f"{deadline:%a}, {deadline:%b} {deadline.day}"


def _welcome_variables(ctx: RenderContext) -> dict[str, str]:
    return {"INTRO_DEADLINE": intro_deadline_text(
        ctx.user.get("createdDatetime"), ctx.user_properties.get("timezone"))}


def _welcome_template(ctx: RenderContext) -> str:
    """$49.99 for accounts that started on 1.2.2 or later, today's $59.99 design otherwise."""
    return "welcome-4999" if on_4999_price(ctx) else "welcome"


def _not_premium(ctx: RenderContext) -> bool:
    """Premium users get nothing from a welcome that sells Premium."""
    return not ctx.is_premium()


# --------------------------------------------------------------------------- last call
def _last_call_variables(ctx: RenderContext) -> dict[str, str]:
    """The same date the welcome promised, upper case: "SUN, DEC 13"."""
    return {"INTRO_DEADLINE_UPPER": intro_deadline_text(
        ctx.user.get("createdDatetime"), ctx.user_properties.get("timezone")).upper()}


def _last_call_precondition(ctx: RenderContext) -> bool:
    """Still free, and on the $49.99 price. The design quotes $49.99; an account that started on
    an older version is being sold $59.99 by its app, so it gets no last call at all."""
    return on_4999_price(ctx) and not ctx.is_premium()


# --------------------------------------------------------------------------- welcome to premium
# One member card per year exists (`email-assets/welcome-premium/v1/member-card-<year>.png`), so
# the year is clamped into that range. Add a card and widen this together, or the email will
# point at an image that is not there (the asset test checks the same range).
MEMBER_CARD_YEARS = (2026, 2028)


def member_since_year(first_grant_start: str | None, now: datetime | None = None) -> str:
    """Year of the member's first entitlement, clamped to the cards that exist. Falls back to the
    current year when there is no grant to read (the trigger fires just after one is written)."""
    year = None
    if first_grant_start:
        try:
            year = datetime.fromisoformat(first_grant_start.replace("Z", "+00:00")).year
        except ValueError:
            year = None
    if year is None:
        year = (now or datetime.now(timezone.utc)).year
    low, high = MEMBER_CARD_YEARS
    return str(min(max(year, low), high))


def _welcome_premium_variables(ctx: RenderContext) -> dict[str, str]:
    return {"MEMBER_SINCE_YEAR": member_since_year(ctx.first_grant_lookup())}


REGISTRY: dict[str, EmailType] = {
    # ---- Transactional.
    "password-reset": EmailType(
        key="password-reset",
        subject="Password Reset Code",
        template="password-reset",
        category=TRANSACTIONAL,
        config_set_env="PASSWORD_RESET_CONFIG_SET",
    ),

    # ---- Content.
    # THE WELCOME (Option C, 2026-12-11). Queued by the "new_user" series 5 minutes after sign-up,
    # and sent only to users still free at send time. Content rather than transactional because it
    # is mostly a Premium offer: it carries an unsubscribe, and unsubscribing removes the user from
    # "Product news and offers". Keeps the WELCOME config set so its CloudWatch history continues.
    # The template supplies its own footer ({{UNSUBSCRIBE_URL}}), so none is injected.
    "welcome": EmailType(
        key="welcome",
        subject="You\u2019re in. Now show up.",
        template="welcome",
        # TWO DESIGNS, ONE EMAIL (2026-12-14): `welcome-4999` for accounts that started on 1.2.2
        # or later, `welcome` ($59.99) for everyone else. Same type, log rows and config set.
        template_for=_welcome_template,
        category="product_news",
        precondition=_not_premium,
        variables=_welcome_variables,
        config_set_env="WELCOME_CONFIG_SET",
    ),
    # LAST CALL. Queued by "new_user" 48 hours after sign-up, which is about 24 hours before the
    # 72-hour intro price ends. Only for accounts on the $49.99 price, and only while still free.
    "last-call": EmailType(
        key="last-call",
        subject="Last call for $49.99 a year",
        template="last-call",
        category="product_news",
        precondition=_last_call_precondition,
        variables=_last_call_variables,
    ),
    # WELCOME TO PREMIUM. Never queued: the entitlements service fires it through SEND_ONCE when a
    # user's FIRST entitlement grant is created (a trial start counts), so it reaches each member
    # once. Not a sales email, but it is content, so it honours unsubscribes.
    "welcome-premium": EmailType(
        key="welcome-premium",
        subject="You\u2019re Premium.",
        template="welcome-premium",
        category="product_news",
        variables=_welcome_premium_variables,
    ),
    # MEET THE NEW LIFT THE BULL. Never queued by the system: a one-off loaded by hand with
    # `scripts/schedule_emails.py` for accounts created before 1.2.0 (the Jan 5 offer's cohort).
    "meet-the-new": EmailType(
        key="meet-the-new",
        subject="Meet the New Lift the Bull",
        template="meet-the-new",
        category="product_news",
        precondition=_not_premium,
    ),
    # A content email that exists only to prove the path on staging: footer, List-Unsubscribe
    # headers, the preference check and the content config set. Replace with real ones.
    "sample-content": EmailType(
        key="sample-content",
        subject="A sample from Lift the Bull",
        template="sample-content",
        category="training_tips",
        staging_only=True,
    ),
}

# Lifecycle sequences, enqueued in one call (`ENQUEUE_SERIES`). Each entry is an email type and
# how long after the trigger it is due. Auth enqueues "new_user" at sign-up, from both the email
# and the Sign in with Apple paths.
#
# THE WELCOME IS 5 MINUTES OUT, which in practice means the next 15-minute sweep after that: 5–20
# minutes after sign-up. The delay gives an immediate purchase time to land, so the premium check
# at send time can skip someone who has already subscribed.
#
# LAST CALL IS 48 HOURS OUT: 24 hours before the 72-hour intro window (`INTRO_WINDOW`) closes. The
# offset runs from enqueue, which is seconds after `createdDatetime`, and the 15-minute bins add up
# to a quarter hour, so the reader has roughly a day left. Its precondition decides whether it
# actually sends (1.2.2+ and still free).
SERIES: dict[str, list[tuple[str, timedelta]]] = {
    "new_user": [
        ("welcome", timedelta(minutes=5)),
        ("last-call", INTRO_WINDOW - timedelta(hours=24)),
    ],
}


def get(key: str) -> EmailType | None:
    return REGISTRY.get(key)


def category_for(key: str) -> str | None:
    spec = REGISTRY.get(key)
    return spec.category if spec else None
