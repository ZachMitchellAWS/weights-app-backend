#!/usr/bin/env python3
"""
Schedule the `meet-the-new` push ("Meet the new Lift the Bull"). REVIEW FIRST, WRITE ONLY ON --commit.

Built 2026-12-28 for one cohort: free users who unlocked their starting strength tier and then
went quiet. Nearly all were last seen on a pre-1.2.0 build, so they have never opened the new
app; iOS has most likely auto-updated it in the background. Copy lives in
`services/notifications/lambda/utils/notification_types.py`, resolved at send time.

Selection (all must hold), the same cohort `make plot-lapsed-cohort` draws:
  * a real account: revenue exclusions (`TEST_ACCOUNT_SUBSTRINGS`, `NON_CUSTOMER_EMAILS`);
  * `hasMetStrengthTierConditions` is true;
  * no set logged in the last --idle-days (14);
  * a usable APNs token, exactly as the sender finds one (`schedule_tier_nudges.usable_token_owners`);
  * no live non-sandbox entitlement grant (free).
One send per run: anyone with a queued task or any log row of this type is skipped, so running
it twice by mistake sends nothing new. A deliberate later re-send passes --resend, which skips
only users who still have a task queued.

Schedule: --local-time (16:00) on --date in each user's own timezone, spread over --slots
(4) 15-minute slots. Where that time has already passed, the user goes in the --fallback-tz
(New York) slots instead; a slot that has passed there too is dropped, never sent late.

Usage (from WeightApp-backend/):
    python scripts/schedule_meet_the_new_push.py --date 2026-12-29            # review, writes nothing
    python scripts/schedule_meet_the_new_push.py --date 2026-12-29 --commit
    # everyone at the next sweep (within 15 minutes)
    python scripts/schedule_meet_the_new_push.py --asap --commit
    # staging test: one account, next sweep, bypassing the precondition
    python scripts/schedule_meet_the_new_push.py --env staging --user-id <uuid> --asap \
        --bypass-precondition --commit
"""

import argparse
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError, NoCredentialsError

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "services" / "notifications" / "lambda"))

from scripts.plot_user_lift_timelines import REGION, scan_users, table_name  # noqa: E402
from scripts.report_subscription_status import (  # noqa: E402
    NON_CUSTOMER_EMAILS,
    TEST_ACCOUNT_SUBSTRINGS,
)
from scripts.schedule_tier_nudges import (  # noqa: E402
    _scan,
    active_paid_users,
    usable_token_owners,
)
from utils.tasks import bin_for, build_task  # noqa: E402

NOTIFICATION_TYPE = "meet-the-new"
# A slot closer than this is treated as passed: the task must exist before its sweep runs.
MIN_LEAD = timedelta(minutes=2)
STEP = timedelta(minutes=15)


def zone_for(name):
    try:
        if name:
            return ZoneInfo(name), name, False
    except (ZoneInfoNotFoundError, ValueError):
        pass
    return None, None, True


def due_utc(date: str, local_time: str, zone: ZoneInfo) -> datetime:
    day = datetime.strptime(date, "%Y-%m-%d")
    t = datetime.strptime(local_time, "%H:%M").time()
    return datetime.combine(day, t, tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)


def last_set(table, user_id: str):
    """Newest non-deleted set's createdDatetime string, or ''."""
    newest, kw = "", {"KeyConditionExpression": Key("userId").eq(user_id),
                      "ProjectionExpression": "createdDatetime, deleted"}
    while True:
        resp = table.query(**kw)
        for s in resp.get("Items", []):
            if s.get("deleted") is not True:
                newest = max(newest, s.get("createdDatetime") or "")
        if "LastEvaluatedKey" not in resp:
            return newest
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def already_handled(ddb, env: str, user_ids, resend: bool = False) -> set:
    """Users with this type queued, or (unless `resend`) logged with ANY outcome."""
    done = {t["userId"] for t in _scan(ddb, table_name(env, "notification-tasks"))
            if t.get("notificationType") == NOTIFICATION_TYPE}
    if resend:
        return done
    log = ddb.Table(table_name(env, "notification-log"))
    for uid in user_ids:
        kw = {"KeyConditionExpression": Key("userId").eq(uid)}
        while uid not in done:
            resp = log.query(**kw)
            if any(r.get("notificationType") == NOTIFICATION_TYPE for r in resp.get("Items", [])):
                done.add(uid)
            if "LastEvaluatedKey" not in resp:
                break
            kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return done


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--env", default="production", choices=["production", "staging"])
    p.add_argument("--date", help="Local send date, YYYY-MM-DD. Required unless --asap.")
    p.add_argument("--local-time", default="16:00")
    p.add_argument("--slots", type=int, default=4)
    p.add_argument("--fallback-tz", default="America/New_York")
    p.add_argument("--idle-days", type=float, default=14)
    p.add_argument("--user-id", action="append", default=[],
                   help="Exactly these users, bypassing selection (the staging test path).")
    p.add_argument("--asap", action="store_true", help="Due at the next sweep instead of --date.")
    p.add_argument("--resend", action="store_true",
                   help="Send again to users already sent this type (still skips anyone queued).")
    p.add_argument("--bypass-precondition", action="store_true", help="Requires --user-id.")
    p.add_argument("--commit", action="store_true", help="Actually write the tasks.")
    args = p.parse_args()

    if args.bypass_precondition and not args.user_id:
        print("--bypass-precondition requires --user-id.", file=sys.stderr)
        return 2
    if not args.asap and not args.date:
        print("--date is required (or --asap).", file=sys.stderr)
        return 2
    if args.slots < 1:
        print("--slots must be at least 1.", file=sys.stderr)
        return 2
    try:
        fallback = ZoneInfo(args.fallback_tz)
        if args.date:
            due_utc(args.date, args.local_time, fallback)
    except (ZoneInfoNotFoundError, ValueError) as e:
        print(f"Bad --date / --local-time / --fallback-tz: {e}", file=sys.stderr)
        return 2

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        ddb = boto3.Session(region_name=REGION).resource("dynamodb")
        props = {r["userId"]: r for r in _scan(ddb, table_name(args.env, "user-properties"))}
        dropped, chosen = Counter(), []
        if args.user_id:
            chosen = [{"userId": u, "email": ""} for u in args.user_id]
        else:
            tokens = usable_token_owners(ddb, args.env, props)
            paid = active_paid_users(ddb, args.env, now)
            sets_t = ddb.Table(table_name(args.env, "lift-sets"))
            idle_cut = (now - timedelta(days=args.idle_days)).strftime("%Y-%m-%dT%H:%M:%S")
            for u in scan_users(ddb, args.env, TEST_ACCOUNT_SUBSTRINGS):
                if (u.get("email") or "").lower() in NON_CUSTOMER_EMAILS:
                    dropped["test / non-customer account"] += 1
                elif props.get(u["userId"], {}).get("hasMetStrengthTierConditions") is not True:
                    dropped["tier not unlocked"] += 1
                elif last_set(sets_t, u["userId"]) >= idle_cut:
                    dropped[f"set logged in last {args.idle_days:g}d"] += 1
                elif u["userId"] not in tokens:
                    dropped["no usable APNs token"] += 1
                elif u["userId"] in paid:
                    dropped["premium"] += 1
                else:
                    chosen.append(u)
        done = already_handled(ddb, args.env, [u["userId"] for u in chosen], args.resend)
    except NoCredentialsError:
        print("No AWS credentials found.", file=sys.stderr)
        return 1
    except ClientError as e:
        print(f"AWS error: {e}", file=sys.stderr)
        return 1

    groups, starts, fell_back, assumed = defaultdict(list), {}, Counter(), 0
    for u in chosen:
        if u["userId"] in done:
            dropped["already queued or sent"] += 1
            continue
        if args.asap:
            groups["next sweep"].append(u)
            starts["next sweep"] = now
            continue
        zone, label, was_assumed = zone_for(props.get(u["userId"], {}).get("timezone"))
        if was_assumed:
            assumed += 1
            zone, label = fallback, f"{args.fallback_tz} (assumed)"
        start = due_utc(args.date, args.local_time, zone)
        if start <= now + MIN_LEAD:
            fell_back[label] += 1
            label, start = args.fallback_tz, due_utc(args.date, args.local_time, fallback)
        groups[label].append(u)
        starts[label] = start

    plan = []
    for label, members in groups.items():
        if args.asap:
            plan += [(u, now, label) for u in members]
            continue
        slots = [starts[label] + i * STEP for i in range(args.slots)]
        for i, u in enumerate(sorted(members, key=lambda x: x["userId"])):
            due = slots[i % len(slots)]
            if due <= now + MIN_LEAD:
                dropped["send slot already passed"] += 1
                continue
            plan.append((u, due, label))

    when = "next sweep" if args.asap else f"{args.date} {args.local_time} local, {args.slots} x 15-min slots"
    print(f"\n{NOTIFICATION_TYPE} push — {args.env} — {when}   now {now:%Y-%m-%d %H:%M} UTC")
    print(f"  queue {len(plan)}" + ("  (bypass precondition)" if args.bypass_precondition else ""))
    for reason, n in dropped.most_common():
        print(f"  dropped: {reason:<36} {n}")
    if assumed:
        print(f"  no timezone recorded, assumed {args.fallback_tz}: {assumed}")
    if fell_back:
        print(f"  local time passed, sent in the {args.fallback_tz} slots instead: {sum(fell_back.values())}  ("
              + ", ".join(f"{z} ×{n}" for z, n in fell_back.most_common(6)) + ")")
    per_slot = defaultdict(Counter)
    for _, due, label in plan:
        per_slot[bin_for(due)][label.replace("America/", "")] += 1
    print("\nBy due slot (UTC):")
    for slot in sorted(per_slot):
        zc = per_slot[slot]
        print(f"  {slot}  {sum(zc.values()):>4}   " + ", ".join(f"{z} ×{n}" for z, n in zc.most_common(4))
              + (f", +{len(zc) - 4} zones" if len(zc) > 4 else ""))

    if not args.commit:
        print("\nDry run — nothing written. Add --commit to queue these.")
        return 0
    table = ddb.Table(table_name(args.env, "notification-tasks"))
    for u, due, _ in plan:
        item = build_task(u["userId"], NOTIFICATION_TYPE, due)
        if args.bypass_precondition:
            item["bypassPrecondition"] = True
        table.put_item(Item=item)
    print(f"\nQueued {len(plan)} task(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
