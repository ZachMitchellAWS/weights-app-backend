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
    # A subject per template, for a design whose subject differs from the type's. A template not
    # listed here uses `subject`. Keyed by template rather than chosen separately so the subject
    # can never disagree with the design that went out.
    template_subjects: dict[str, str] = field(default_factory=dict)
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

    def subject_for(self, template: str) -> str:
        return self.template_subjects.get(template, self.subject)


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


# 1.2.0 is the release with the 3D model. "Meet the new Lift the Bull" exists to get users onto it.
THREE_D_MODEL_VERSION = (1, 2, 0)


def app_version(ctx: RenderContext) -> tuple[int, ...] | None:
    """The version the user is on NOW, as far as we know: `latestAppVersion` (pushed by the app
    on launch when it changes), else `firstAppVersion` (written at sign-up), else None. The first
    version stands in only when the latest is missing — an account that started on 1.2.x is on at
    least that."""
    props = ctx.user_properties
    return parse_version(props.get("latestAppVersion")) or parse_version(props.get("firstAppVersion"))


def _before_3d_model(ctx: RenderContext) -> bool:
    """Still on a version before 1.2.0, or no version on record (the field is recent, so the
    oldest accounts have none). Checked at SEND time, so anyone who updates between scheduling and
    their slot is skipped. Also what `scripts/schedule_meet_the_new.py` selects with."""
    version = app_version(ctx)
    if version is None:
        return True
    width = max(len(version), len(THREE_D_MODEL_VERSION))
    pad = lambda v: v + (0,) * (width - len(v))  # noqa: E731
    return pad(version) < pad(THREE_D_MODEL_VERSION)


def _tier_nudge_audience(ctx: RenderContext) -> bool:
    """Started on 1.2.0 or later, still free, and has not unlocked the starting strength tier.
    Checked at send time, so unlocking the tier or subscribing before the slot skips them.
    `hasMetStrengthTierConditions` is compared with `is not True`, so a missing key counts as
    "not yet" — the same rule the tier push nudge uses."""
    return (first_version_at_least(ctx, THREE_D_MODEL_VERSION)
            and ctx.user_properties.get("hasMetStrengthTierConditions") is not True
            and not ctx.is_premium())


# 1.2.3 is the first release that records `firstLiftTabSeenAt` (a new user's first Lift tab after
# onboarding, i.e. they got past the post-onboarding paywall). Before it the property never exists,
# so its absence means something only for accounts that started on 1.2.3 or later.
LIFT_TAB_TRACKED_VERSION = (1, 2, 3)


def still_before_lift_tab(ctx: RenderContext) -> bool:
    """Started on 1.2.3+ and has not reached the Lift tab: still in onboarding or on the
    post-onboarding paywall. Judged by the FIRST app version, not the latest — an older account
    that later updated never went through a 1.2.3 onboarding, so it never sends the property."""
    return (first_version_at_least(ctx, LIFT_TAB_TRACKED_VERSION)
            and not ctx.user_properties.get("firstLiftTabSeenAt"))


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
    """Three designs, mutually exclusive, decided at send time (premium users get none — that is
    the precondition):

      * `welcome-free`  started on 1.2.3+ and not yet on the Lift tab. No price: its one job is to
                        bring them back into the app.
      * `welcome-4999`  started on 1.2.2+ and past the paywall: the $49.99 offer.
      * `welcome`       started before 1.2.2: the $59.99 offer.
    """
    if still_before_lift_tab(ctx):
        return "welcome-free"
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
        # THREE DESIGNS, ONE EMAIL: `welcome-free` (2026-12-19) for 1.2.3+ accounts that have not
        # reached the Lift tab, `welcome-4999` for 1.2.2+, `welcome` ($59.99) for everyone else.
        # Same type, log rows and config set; see `_welcome_template`.
        template_for=_welcome_template,
        template_subjects={"welcome-free": "You\u2019re in. No subscription needed."},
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
    # TWO EMAILS TO EXISTING USERS (2026-12-19), both loaded by hand with
    # `scripts/schedule_emails.py`, never queued by the system; the audience is chosen there.
    #
    # MEET THE NEW LIFT THE BULL goes first. No price: the app has changed, update it. Both
    # buttons go to the App Store listing. Sent only while the user is still before 1.2.0 (or has
    # no version on record) — checked at send time, so an update before their slot skips them.
    # Premium is NOT skipped here; which premium users are scheduled at all is the script's call
    # (`scripts/schedule_meet_the_new.py`). (Until 2026-12-19 this key was the offer email below;
    # it was never sent under the old design.)
    "meet-the-new": EmailType(
        key="meet-the-new",
        subject="Meet the new Lift the Bull",
        template="meet-the-new",
        category="product_news",
        precondition=_before_3d_model,
    ),
    # TIER NUDGE (2026-12-20). A hand-loaded one-off (`scripts/schedule_no_subscription_email.py`; not the push
    # `scripts/schedule_tier_nudges.py`) to accounts
    # that started on 1.2.0+, are free and have not unlocked their starting strength tier. Reuses
    # the free welcome's design — "No subscription needed", the Foundation card, "one set of each
    # unlocks your strength tier" — with its own subject, because these people already had a
    # welcome and "You're in." would read as a second one. Logged under its own type.
    "tier-nudge": EmailType(
        key="tier-nudge",
        subject="No subscription needed",
        template="welcome-free",
        category="product_news",
        precondition=_tier_nudge_audience,
    ),
    # EARLY MEMBER PRICE goes later: the $49.99 offer to accounts created before 1.2.0 (the Jan 5
    # offer's cohort). Skipped for anyone already Premium. "Jan 5" and "1.2.2" are live text in
    # the template and in this subject's preview; change them together.
    "early-member-price": EmailType(
        key="early-member-price",
        subject="Early members get $49.99 a year",
        template="early-member-price",
        category="product_news",
        precondition=_not_premium,
    ),
    # EARLY MEMBER LAST CALL goes last (2026-12-28): the final reminder about the same $49.99
    # offer, to the same audience as `early-member-price`, after New Year and before Jan 5. The
    # Last call design with early member wording. Same fixed text ("Jan 5", "1.2.2") as the offer
    # email, and "This is the last reminder." holds only if nothing about this price follows it.
    "early-member-last-call": EmailType(
        key="early-member-last-call",
        subject="Last call for your early member price",
        template="early-member-last-call",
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
