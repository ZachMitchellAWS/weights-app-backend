#!/usr/bin/env python3
"""
Schedule "Meet the new Lift the Bull" (`meet-the-new`) for users still before 1.2.0.
REVIEW FIRST, WRITE ONLY ON --commit.

Pulls the audience and loads the email queue in one run, with each user's email due inside a
local-time window on one date — by default 5 to 7 PM in their own timezone — spread across the
sweep's 15-minute slots so no single sweep sends the whole campaign.

Who
---
  * App version before 1.2.0, or no version on record. "Version" is `latestAppVersion`, falling
    back to `firstAppVersion` — exactly `email_types._before_3d_model`, the same function the
    email service runs again AT SEND TIME, so anyone who updates before their slot is skipped.
  * Free users: all of them.
  * Premium users (an entitlement grant still running): only if they logged a set in the 7 days
    before this run. Checked HERE only; the email service has no access to lift sets.

Always dropped, and reported
----------------------------
  test / non-customer accounts, no address, suppressed (hard bounce or complaint), opted out of
  product news (or everything), a `meet-the-new` already queued, a `meet-the-new` already
  delivered, and any slot already in the past when this runs (it would send immediately).

When
----
  `--date` (local), from `--window-start` to `--window-end` (local, default 17:00-19:00), in the
  user's `timezone`; New York when it is missing or not a real zone. The window is cut into
  15-minute slots (17:00, 17:15 ... 18:45) and each timezone's users are dealt across them in
  turn, ordered by userId — even within a zone, and the same answer on a rerun.

Usage
-----
    # from WeightApp-backend/
    python scripts/schedule_meet_the_new.py --env production --date 2026-12-20        # review
    python scripts/schedule_meet_the_new.py --env production --date 2026-12-20 --commit

    # staging test with exact users (no exclusions, version and premium filters still apply)
    python scripts/schedule_meet_the_new.py --env staging --date 2026-12-20 --user-id <uuid>
"""

import argparse
import sys
from collections import Counter
from datetime import timedelta

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError, NoCredentialsError

from campaign_schedule import (  # noqa: E402 - also puts the Lambda's `utils` on the path
    EmailChecks, check_window, deal_into_slots, is_premium, print_slots, scan, utc_now,
)
from scripts.plot_user_lift_timelines import REGION, table_name  # noqa: E402
from utils import email_types  # noqa: E402
from utils.tasks import build_task  # noqa: E402

EMAIL_TYPE = "meet-the-new"
RECENT_SET_DAYS = 7


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", default="production", choices=["production", "staging"])
    parser.add_argument("--date", required=True, help="Local date, YYYY-MM-DD.")
    parser.add_argument("--window-start", default="17:00", help="Local time, HH:MM. Default 17:00.")
    parser.add_argument("--window-end", default="19:00", help="Local time, HH:MM, exclusive. Default 19:00.")
    parser.add_argument("--user-id", action="append", default=[],
                        help="Exactly these users (test/customer exclusions not applied).")
    parser.add_argument("--commit", action="store_true", help="Actually write the tasks.")
    args = parser.parse_args()

    error = check_window(args.date, args.window_start, args.window_end)
    if error:
        print(error, file=sys.stderr)
        return 2

    now = utc_now()
    recent_cutoff = (now - timedelta(days=RECENT_SET_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")

    ddb = boto3.Session(region_name=REGION).resource("dynamodb")
    t = {name: ddb.Table(table_name(args.env, name)) for name in (
        "users", "user-properties", "email-suppressions", "email-preferences", "email-tasks",
        "email-log", "entitlement-grants", "lift-sets")}

    try:
        if args.user_id:
            users = [t["users"].get_item(Key={"userId": u}).get("Item") or {"userId": u}
                     for u in args.user_id]
        else:
            users = scan(t["users"], ProjectionExpression="userId, emailAddress")
        props = {p["userId"]: p for p in scan(
            t["user-properties"],
            ProjectionExpression="userId, latestAppVersion, firstAppVersion, #tz",
            ExpressionAttributeNames={"#tz": "timezone"})}
        checks = EmailChecks(t, EMAIL_TYPE, exact_users=bool(args.user_id))

        chosen, dropped, versions = [], Counter(), Counter()
        premium_kept = premium_dropped = 0
        for u in users:
            uid = u["userId"]
            p = props.get(uid, {})
            if checks.is_test_account(u):
                dropped["test / non-customer account"] += 1
                continue
            ctx = email_types.RenderContext(user_id=uid, user=u, user_properties=p)
            if not email_types._before_3d_model(ctx):
                dropped["on 1.2.0 or later"] += 1
                continue
            reason = checks.drop_reason(u)
            if reason:
                dropped[reason] += 1
                continue

            # Premium: only the ones who trained this week.
            if is_premium(t["entitlement-grants"], uid, now):
                recent = [s for s in t["lift-sets"].query(
                    IndexName="userId-createdDatetime-index",
                    KeyConditionExpression=Key("userId").eq(uid)
                    & Key("createdDatetime").gte(recent_cutoff)).get("Items", [])
                    if not s.get("deleted")]
                if not recent:
                    premium_dropped += 1
                    dropped[f"premium, no set in {RECENT_SET_DAYS} days"] += 1
                    continue
                premium_kept += 1

            version = p.get("latestAppVersion") or (
                f"{p['firstAppVersion']} (first)" if p.get("firstAppVersion") else "none")
            versions[version] += 1
            chosen.append((u, p))
    except NoCredentialsError:
        print("No AWS credentials found.", file=sys.stderr)
        return 1
    except ClientError as e:
        print(f"AWS error: {e}", file=sys.stderr)
        return 1

    plan, past = deal_into_slots(chosen, args.date, args.window_start, args.window_end, now)
    if past:
        dropped["slot already passed"] = sum(past.values())

    print(f"\n{EMAIL_TYPE} — {args.env} — {args.date} {args.window_start}-{args.window_end} local")
    print(f"  candidates {len(users)}  ->  queue {len(plan)}")
    for reason, n in dropped.most_common():
        print(f"  dropped: {reason:<32} {n}")
    print(f"  premium kept (set in last {RECENT_SET_DAYS} days): {premium_kept}   "
          f"premium dropped: {premium_dropped}")
    if past:
        print("  slot passed by zone: " + ", ".join(f"{z} ×{n}" for z, n in past.most_common()))

    print("\nBy app version:")
    for v, n in sorted(versions.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"  {v:<16} {n}")

    print_slots(plan)

    if not args.commit:
        print("\nDry run — nothing written. Add --commit to queue these.")
        return 0

    with t["email-tasks"].batch_writer() as batch:
        for u, due, _ in plan:
            batch.put_item(Item=build_task(u["userId"], EMAIL_TYPE, due))
    print(f"\nQueued {len(plan)} task(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
