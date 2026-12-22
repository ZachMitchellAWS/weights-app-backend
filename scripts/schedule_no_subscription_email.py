#!/usr/bin/env python3
"""
Schedule the "No subscription needed" EMAIL (email type `tier-nudge`). REVIEW FIRST, WRITE ONLY ON --commit.

NOT THE PUSH. `scripts/schedule_tier_nudges.py` queues the tier-unlock APNs push
(`unlock-strength-tier-nudge`); this script queues an email. Named apart on purpose.

A hand-loaded one-off, meant to be RUN AGAIN every few days to catch newer sign-ups. Each run
pulls the audience and loads the email queue, with each user's email due inside a local-time
window on one date — by default 5 to 7 PM in their own timezone — spread across the sweep's
15-minute slots.

Who
---
  * First app version 1.2.0 or later, still free, starting strength tier not unlocked —
    `email_types._tier_nudge_audience`, the same function the email service runs again AT SEND
    TIME (so unlocking the tier or subscribing before the slot skips them).
  * Account at least --min-age-days old (default 1) at the moment of the run. That moment minus
    the age is the run's CUTOFF, printed at the top and saved with the run.
  * Anyone who has not had this email yet. Reruns need no date range: "already delivered" and
    "already queued" stop repeats, so each run takes everyone now eligible — new sign-ups, and
    anyone skipped before (a trial that lapsed, say).

Always dropped, and reported
----------------------------
  test / non-customer accounts, no address, suppressed, unsubscribed, already queued, already
  delivered, a slot already in the past, and — never expected, since that email needs a version
  before 1.2.0 — anyone with "Meet the new Lift the Bull" queued or delivered.

Recipients who still have the 48-hour last-call queued are NOT dropped; the count is shown.

The record
----------
Every --commit appends {run_at, cutoff, env, date, window, queued, user_ids} to
`campaigns/no-subscription-email-runs.json`, and every run prints the earlier ones first.

Usage
-----
    # from WeightApp-backend/
    python scripts/schedule_no_subscription_email.py --env production --date 2026-12-20            # review
    python scripts/schedule_no_subscription_email.py --env production --date 2026-12-20 --commit
"""

import argparse
import json
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

import boto3
from botocore.exceptions import ClientError, NoCredentialsError

from campaign_schedule import (  # noqa: E402 - also puts the Lambda's `utils` on the path
    EmailChecks, check_window, deal_into_slots, delivered_user_ids, is_premium, print_slots,
    queued_types, scan, utc_now,
)
from scripts.plot_user_lift_timelines import REGION, table_name  # noqa: E402
from utils import email_types  # noqa: E402
from utils.tasks import build_task  # noqa: E402

EMAIL_TYPE = "tier-nudge"
OTHER_CAMPAIGN = "meet-the-new"
RUNS_FILE = Path(__file__).resolve().parent.parent / "campaigns" / "no-subscription-email-runs.json"


def load_runs() -> list[dict]:
    if not RUNS_FILE.exists():
        return []
    return json.loads(RUNS_FILE.read_text())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", default="production", choices=["production", "staging"])
    parser.add_argument("--date", required=True, help="Local date, YYYY-MM-DD.")
    parser.add_argument("--window-start", default="17:00", help="Local time, HH:MM. Default 17:00.")
    parser.add_argument("--window-end", default="19:00", help="Local time, HH:MM, exclusive. Default 19:00.")
    parser.add_argument("--min-age-days", type=float, default=1.0,
                        help="Account age at least this many days at run time. Default 1.")
    parser.add_argument("--user-id", action="append", default=[],
                        help="Exactly these users (test/customer exclusions not applied).")
    parser.add_argument("--commit", action="store_true", help="Actually write the tasks.")
    args = parser.parse_args()

    error = check_window(args.date, args.window_start, args.window_end)
    if error:
        print(error, file=sys.stderr)
        return 2

    now = utc_now()
    cutoff = now - timedelta(days=args.min_age_days)
    cutoff_iso = cutoff.strftime("%Y-%m-%dT%H:%M:%S")

    previous = [r for r in load_runs() if r.get("env") == args.env]
    if previous:
        print(f"Earlier {args.env} runs ({RUNS_FILE.name}):")
        for r in previous:
            print(f"  run {r['run_at']}  cutoff {r['cutoff']}  for {r['date']} {r['window']}  "
                  f"queued {r['queued']}")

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
            t["user-properties"],
            ProjectionExpression="userId, firstAppVersion, latestAppVersion, "
                                 "hasMetStrengthTierConditions, #tz",
            ExpressionAttributeNames={"#tz": "timezone"})}
        checks = EmailChecks(t, EMAIL_TYPE, exact_users=bool(args.user_id))
        other_delivered = delivered_user_ids(t["email-log"], OTHER_CAMPAIGN)

        chosen, dropped, versions = [], Counter(), Counter()
        last_call_pending = 0
        for u in users:
            uid = u["userId"]
            p = props.get(uid, {})
            if checks.is_test_account(u):
                dropped["test / non-customer account"] += 1
                continue
            if email_types.parse_version(p.get("firstAppVersion")) is None or \
                    not email_types.first_version_at_least(
                        email_types.RenderContext(user_id=uid, user=u, user_properties=p),
                        email_types.THREE_D_MODEL_VERSION):
                dropped["first version before 1.2.0 / none"] += 1
                continue
            if p.get("hasMetStrengthTierConditions") is True:
                dropped["tier already unlocked"] += 1
                continue
            if (u.get("createdDatetime") or "9999")[:19] > cutoff_iso:
                dropped[f"younger than {args.min_age_days:g} day(s)"] += 1
                continue
            reason = checks.drop_reason(u)
            if reason:
                dropped[reason] += 1
                continue
            if is_premium(t["entitlement-grants"], uid, now):
                dropped["premium"] += 1
                continue
            queued = queued_types(t["email-tasks"], uid)
            if OTHER_CAMPAIGN in queued or uid in other_delivered:
                dropped["OVERLAP: has meet-the-new"] += 1
                continue
            if "last-call" in queued:
                last_call_pending += 1
            versions[p.get("firstAppVersion")] += 1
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
    print(f"  cutoff (accounts created at or before): {cutoff_iso} UTC")
    print(f"  candidates {len(users)}  ->  queue {len(plan)}")
    for reason, n in dropped.most_common():
        print(f"  dropped: {reason:<36} {n}")
    overlap = dropped.get("OVERLAP: has meet-the-new", 0)
    print(f"  overlap with {OTHER_CAMPAIGN}: {overlap}" + ("" if overlap == 0 else "   <-- UNEXPECTED"))
    print(f"  also have last-call queued (sent anyway): {last_call_pending}")
    if past:
        print("  slot passed by zone: " + ", ".join(f"{z} ×{n}" for z, n in past.most_common()))

    print("\nBy first app version:")
    for v, n in sorted(versions.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"  {v:<16} {n}")

    print_slots(plan)

    if not args.commit:
        print("\nDry run — nothing written. Add --commit to queue these and save the cutoff.")
        return 0

    with t["email-tasks"].batch_writer() as batch:
        for u, due, _ in plan:
            batch.put_item(Item=build_task(u["userId"], EMAIL_TYPE, due))

    runs = load_runs()
    runs.append({
        "run_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cutoff": cutoff_iso + "Z",
        "env": args.env,
        "date": args.date,
        "window": f"{args.window_start}-{args.window_end}",
        "min_age_days": args.min_age_days,
        "queued": len(plan),
        "user_ids": sorted(u["userId"] for u, _, _ in plan),
    })
    RUNS_FILE.parent.mkdir(parents=True, exist_ok=True)
    RUNS_FILE.write_text(json.dumps(runs, indent=2) + "\n")
    print(f"\nQueued {len(plan)} task(s). Run saved to {RUNS_FILE.relative_to(RUNS_FILE.parent.parent)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
