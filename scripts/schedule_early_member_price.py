#!/usr/bin/env python3
"""
Schedule the early member price emails for pre-1.2.0 accounts. REVIEW FIRST, WRITE ONLY ON --commit.

  --type early-member-price      "Early members get $49.99 a year" (default). Sent 2026-12-28.
  --type early-member-last-call  "Last call for your early member price", after New Year and
                                 before the price ends on Jan 5.

Both follow `meet-the-new` (2026-12-20/21) and go to the same audience, below.

Who
---
  * Accounts created before 2026-12-09T15:30:00Z — 1.2.0's App Store release and EXACTLY the
    app's own test for this offer (`IntroOfferService.returningCutoff`): those accounts see the
    $49.99 yearly price with a countdown to the end of Jan 5, 2027 (local) in 1.2.2+.
  * Not Premium (no entitlement grant still running). The email service checks this again AT
    SEND TIME (`_not_premium`), so anyone who subscribes before their slot is skipped.

Always dropped, and reported
----------------------------
  test / non-customer accounts, no address, suppressed (hard bounce or complaint), opted out of
  product news (or everything), this --type already queued or already delivered.

When
----
  Spread over --slots 15-minute slots (default 4: 16:00, 16:15, 16:30, 16:45) starting at
  --local-time (default 16:00) on --date, in the user's own `timezone` (New York when missing or
  not a real zone). Each zone's users are dealt across the slots in turn, ordered by userId — even,
  and the same answer on a rerun. If --local-time has already passed for a user when this runs,
  they go into the same slots in --fallback-tz instead (default America/New_York — 16:00 New
  York is 13:00 Pacific). Any slot that has passed by then is dropped and reported: a past due
  time would send at the very next sweep.

Usage
-----
    # from WeightApp-backend/
    python scripts/schedule_early_member_price.py --date 2026-12-28              # review
    python scripts/schedule_early_member_price.py --date 2026-12-28 --commit
    python scripts/schedule_early_member_price.py --type early-member-last-call --date 2027-01-03

    # staging test with exact users (exclusions not applied; created/premium filters still are)
    python scripts/schedule_early_member_price.py --env staging --date 2026-12-28 --user-id <uuid>
"""

import argparse
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import boto3
from botocore.exceptions import ClientError, NoCredentialsError

from campaign_schedule import (  # noqa: E402 - also puts the Lambda's `utils` on the path
    EmailChecks, is_premium, scan, utc_now, zone_for,
)
from scripts.plot_user_lift_timelines import REGION, parse_dt, table_name  # noqa: E402
from utils.tasks import bin_for, build_task  # noqa: E402

EMAIL_TYPES = ("early-member-price", "early-member-last-call")
# `IntroOfferService.returningCutoff` (1_796_830_200) — keep the two identical.
RETURNING_CUTOFF = datetime(2026, 12, 9, 15, 30, 0)
# A due time closer than this is treated as passed: the task must be written before its slot's
# sweep runs, and a slot that is about to fire is effectively "now".
MIN_LEAD = timedelta(minutes=2)


def due_utc(date: str, local_time: str, zone: ZoneInfo) -> datetime:
    """`local_time` on `date` in `zone`, as naive UTC (what `build_task` takes)."""
    day = datetime.strptime(date, "%Y-%m-%d")
    t = datetime.strptime(local_time, "%H:%M").time()
    return datetime.combine(day, t, tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", default="production", choices=["production", "staging"])
    parser.add_argument("--type", default="early-member-price", choices=EMAIL_TYPES)
    parser.add_argument("--date", required=True, help="Local date, YYYY-MM-DD.")
    parser.add_argument("--local-time", default="16:00", help="Local send time, HH:MM. Default 16:00.")
    parser.add_argument("--slots", type=int, default=4,
                        help="Number of 15-minute slots to spread over, from --local-time. Default 4.")
    parser.add_argument("--fallback-tz", default="America/New_York",
                        help="Zone used when the local time has already passed. Default New York.")
    parser.add_argument("--user-id", action="append", default=[],
                        help="Exactly these users (test/customer exclusions not applied).")
    parser.add_argument("--commit", action="store_true", help="Actually write the tasks.")
    args = parser.parse_args()

    try:
        fallback_zone = ZoneInfo(args.fallback_tz)
        due_utc(args.date, args.local_time, fallback_zone)
    except (ZoneInfoNotFoundError, ValueError) as e:
        print(f"Bad --date / --local-time / --fallback-tz: {e}", file=sys.stderr)
        return 2

    now = utc_now()
    ddb = boto3.Session(region_name=REGION).resource("dynamodb")
    t = {name: ddb.Table(table_name(args.env, name)) for name in (
        "users", "user-properties", "email-suppressions", "email-preferences", "email-tasks",
        "email-log", "entitlement-grants")}

    try:
        if args.user_id:
            users = [t["users"].get_item(Key={"userId": u}).get("Item") or {"userId": u}
                     for u in args.user_id]
        else:
            users = scan(t["users"], ProjectionExpression="userId, emailAddress, createdDatetime")
        props = {p["userId"]: p for p in scan(
            t["user-properties"], ProjectionExpression="userId, #tz",
            ExpressionAttributeNames={"#tz": "timezone"})}
        checks = EmailChecks(t, args.type, exact_users=bool(args.user_id))

        chosen, dropped = [], Counter()
        for u in users:
            uid = u["userId"]
            if checks.is_test_account(u):
                dropped["test / non-customer account"] += 1
                continue
            created = parse_dt(u.get("createdDatetime") or "")
            if created is None:
                dropped["no createdDatetime"] += 1
                continue
            if created >= RETURNING_CUTOFF:
                dropped["created on/after 1.2.0 (no Jan 5 offer)"] += 1
                continue
            reason = checks.drop_reason(u)
            if reason:
                dropped[reason] += 1
                continue
            if is_premium(t["entitlement-grants"], uid, now):
                dropped["premium"] += 1
                continue
            chosen.append((u, props.get(uid, {})))
    except NoCredentialsError:
        print("No AWS credentials found.", file=sys.stderr)
        return 1
    except ClientError as e:
        print(f"AWS error: {e}", file=sys.stderr)
        return 1

    if args.slots < 1:
        print("--slots must be at least 1.", file=sys.stderr)
        return 2
    step = timedelta(minutes=15)

    # Group by the zone each user is actually sent in, then deal each group across its slots.
    groups: dict[str, list] = defaultdict(list)
    starts: dict[str, datetime] = {}
    fell_back = Counter()
    for u, p in chosen:
        zone, label = zone_for(p.get("timezone"))
        start = due_utc(args.date, args.local_time, zone)
        if start <= now + MIN_LEAD:
            fell_back[label] += 1
            label, start = args.fallback_tz, due_utc(args.date, args.local_time, fallback_zone)
        groups[label].append(u)
        starts[label] = start

    plan = []
    for label, members in groups.items():
        slots = [starts[label] + i * step for i in range(args.slots)]
        for i, u in enumerate(sorted(members, key=lambda x: x["userId"])):
            due = slots[i % len(slots)]
            if due <= now + MIN_LEAD:
                dropped["send slot already passed"] += 1
                continue
            plan.append((u, due, label))

    print(f"\n{args.type} — {args.env} — {args.date} {args.local_time} local, {args.slots} x 15-min slots "
          f"(else {args.fallback_tz})   now {now:%Y-%m-%d %H:%M} UTC")
    print(f"  candidates {len(users)}  ->  queue {len(plan)}")
    for reason, n in dropped.most_common():
        print(f"  dropped: {reason:<42} {n}")
    if fell_back:
        print(f"  local time passed, sent in the {args.fallback_tz} slots instead: "
              f"{sum(fell_back.values())}  ("
              + ", ".join(f"{z} ×{n}" for z, n in fell_back.most_common(6))
              + (f", +{len(fell_back) - 6} zones" if len(fell_back) > 6 else "") + ")")

    per_slot: dict[str, Counter] = defaultdict(Counter)
    for _, due, label in plan:
        per_slot[bin_for(due)][label.replace("America/", "")] += 1
    print("\nBy due slot (UTC):")
    for slot in sorted(per_slot):
        zc = per_slot[slot]
        detail = ", ".join(f"{z} ×{n}" for z, n in zc.most_common(4))
        more = f", +{len(zc) - 4} zones" if len(zc) > 4 else ""
        print(f"  {slot}  {sum(zc.values()):>4}   {detail}{more}")

    if not args.commit:
        print("\nDry run — nothing written. Add --commit to queue these.")
        return 0

    with t["email-tasks"].batch_writer() as batch:
        for u, due, _ in plan:
            batch.put_item(Item=build_task(u["userId"], args.type, due))
    print(f"\nQueued {len(plan)} task(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
