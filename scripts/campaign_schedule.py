"""
Shared pieces for the hand-loaded email campaigns (`schedule_meet_the_new.py`,
`schedule_no_subscription_email.py`). Not a script.

What every campaign does the same way:
  * the email checks a send would fail anyway (test account, no address, suppressed,
    unsubscribed) plus the two that stop repeats (already queued, already delivered);
  * the local-time window, cut into the sweep's 15-minute slots, with each timezone's users dealt
    across them in turn (ordered by userId: even, and the same answer on a rerun); slots already
    in the past are refused, because the queue would send them at once;
  * the review printout, by UTC slot with the zones in each.
"""

import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from boto3.dynamodb.conditions import Attr, Key

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
# The email utils are Lambda code — add its own root so `utils.*` resolves as it does inside the
# function. Inserted first, so it wins over any other `utils` on the path.
sys.path.insert(0, str(REPO_ROOT / "services" / "email" / "lambda"))

from scripts.report_subscription_status import (  # noqa: E402
    NON_CUSTOMER_EMAILS,
    TEST_ACCOUNT_SUBSTRINGS,
)
from utils import email_types  # noqa: E402
from utils.tasks import BIN_MINUTES, bin_for  # noqa: E402


def scan(table, **kwargs):
    items, k = [], dict(kwargs)
    while True:
        resp = table.scan(**k)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return items
        k["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def zone_for(name: str | None) -> tuple[ZoneInfo, str]:
    """The user's zone, or New York. Returns the zone and the name it is reported under."""
    try:
        if name:
            return ZoneInfo(name), name
    except (ZoneInfoNotFoundError, ValueError):
        pass
    return ZoneInfo(email_types.DEFAULT_TIMEZONE), f"{email_types.DEFAULT_TIMEZONE} (default)"


def window_slots(date: str, start: str, end: str, zone: ZoneInfo) -> list[datetime]:
    """The window's 15-minute slot starts, as naive UTC datetimes (what `build_task` takes)."""
    day = datetime.strptime(date, "%Y-%m-%d")
    first = datetime.combine(day, datetime.strptime(start, "%H:%M").time(), tzinfo=zone)
    last = datetime.combine(day, datetime.strptime(end, "%H:%M").time(), tzinfo=zone)
    out, t = [], first
    while t < last:
        out.append(t.astimezone(timezone.utc).replace(tzinfo=None))
        t += timedelta(minutes=BIN_MINUTES)
    return out


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def grant_now(now: datetime) -> str:
    """`now` in the entitlement-grants `endUtc` format."""
    return now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]


def is_premium(grants_table, uid: str, now: datetime) -> bool:
    """Any entitlement grant still running — the email service's own test."""
    return bool(grants_table.query(
        IndexName="userId-endUtc-index",
        KeyConditionExpression=Key("userId").eq(uid) & Key("endUtc").gt(grant_now(now)),
        Limit=1).get("Items"))


class EmailChecks:
    """The per-user checks every campaign runs, loaded once per run."""

    def __init__(self, tables: dict, email_type: str, exact_users: bool):
        self.tasks = tables["email-tasks"]
        self.email_type = email_type
        self.category = email_types.get(email_type).category
        self.exact_users = exact_users
        self.suppressed = {i["emailAddress"] for i in scan(tables["email-suppressions"],
                                                           ProjectionExpression="emailAddress")}
        self.prefs = {i["userId"]: i for i in scan(tables["email-preferences"])}
        self.delivered = delivered_user_ids(tables["email-log"], email_type)

    def is_test_account(self, user: dict) -> bool:
        """Checked FIRST, before any audience rule, so test accounts are always reported as such.
        Never applied to an exact --user-id list."""
        address = (user.get("emailAddress") or "").strip().lower()
        return not self.exact_users and (any(s in address for s in TEST_ACCOUNT_SUBSTRINGS)
                                         or address in NON_CUSTOMER_EMAILS)

    def drop_reason(self, user: dict) -> str | None:
        """The email checks, run AFTER the campaign's audience rule. None means keep."""
        uid = user["userId"]
        address = (user.get("emailAddress") or "").strip().lower()
        if not address:
            return "no address"
        if address in self.suppressed:
            return "suppressed (bounce/complaint)"
        pref = self.prefs.get(uid) or {}
        if pref.get("optedOutAll") is True or self.category in (pref.get("optedOut") or {}):
            return "unsubscribed"
        if uid in self.delivered:
            return "already delivered"
        if self.email_type in queued_types(self.tasks, uid):
            return "already queued"
        return None


def queued_types(tasks_table, uid: str) -> set[str]:
    return {x.get("emailType") for x in tasks_table.query(
        IndexName="userId-index", KeyConditionExpression=Key("userId").eq(uid),
        ProjectionExpression="emailType").get("Items", [])}


def delivered_user_ids(log_table, email_type: str) -> set[str]:
    return {i["userId"] for i in scan(
        log_table, FilterExpression=Attr("emailType").eq(email_type) & Attr("outcome").eq("delivered"),
        ProjectionExpression="userId")}


def deal_into_slots(chosen: list[tuple[dict, dict]], date: str, start: str, end: str,
                    now: datetime) -> tuple[list[tuple[dict, datetime, str]], Counter]:
    """(user, props) pairs -> [(user, due UTC, zone label)], plus the per-zone count of users
    whose slot had already passed (dropped)."""
    by_zone: dict[str, list] = defaultdict(list)
    zones: dict[str, ZoneInfo] = {}
    for u, p in chosen:
        zone, label = zone_for(p.get("timezone"))
        zones[label] = zone
        by_zone[label].append(u)

    plan, past = [], Counter()
    for label, zone_users in by_zone.items():
        slots = window_slots(date, start, end, zones[label])
        for i, u in enumerate(sorted(zone_users, key=lambda x: x["userId"])):
            due = slots[i % len(slots)]
            if due <= now:
                past[label] += 1
                continue
            plan.append((u, due, label))
    return plan, past


def print_slots(plan: list[tuple[dict, datetime, str]]) -> None:
    per_slot: dict[str, Counter] = defaultdict(Counter)
    for _, due, label in plan:
        per_slot[bin_for(due)][label.replace("America/", "")] += 1
    print("\nBy due slot (UTC):")
    for slot in sorted(per_slot):
        zone_counts = per_slot[slot]
        detail = ", ".join(f"{z} ×{n}" for z, n in zone_counts.most_common(4))
        more = f", +{len(zone_counts) - 4} zones" if len(zone_counts) > 4 else ""
        print(f"  {slot}  {sum(zone_counts.values()):>4}   {detail}{more}")
    if plan:
        print(f"\nFirst send {min(d for _, d, _ in plan):%Y-%m-%d %H:%M} UTC, "
              f"last {max(d for _, d, _ in plan):%Y-%m-%d %H:%M} UTC.")


def check_window(date: str, start: str, end: str) -> str | None:
    """An error message for a bad --date / --window-*, else None."""
    try:
        if not window_slots(date, start, end, ZoneInfo("UTC")):
            return "The window is empty: --window-end must be after --window-start."
    except ValueError as e:
        return f"Bad --date / --window-*: {e}"
    return None
