#!/usr/bin/env python3
"""Activity swimlane for one cohort: unlocked the starting tier, then went quiet.

READ-ONLY against DynamoDB (scans and queries only). Writes one PDF into plots/.

The page is the same one `make activity` draws (`plot_user_lift_timelines._overview_page`):
one row per user, the account-created tick, a dot per set with baselines in amber, and the
days / last set / sets / tier / push / plan / version columns. Only the set of users differs.
`make activity` itself is untouched; this script imports its helpers rather than changing them.

The cohort, by default (built 2026-12-28 to plan a re-engagement push):
  - a real account: revenue exclusions (`report_subscription_status.TEST_ACCOUNT_SUBSTRINGS`
    and `NON_CUSTOMER_EMAILS`), NOT the activity chart's broader `DEFAULT_EXCLUSIONS`;
  - `hasMetStrengthTierConditions` is true (starting strength tier unlocked);
  - no set logged in the last --idle-days (14);
  - a push token that can be sent to: a row in `apns-tokens` that is neither invalid nor
    logged out. That is what a push send would use, so the `push` column on this page reads
    from it too, rather than from the legacy `apnsDeviceToken` field `make activity` shows;
  - not Premium: no entitlement grant still running, the same test the email and push
    services apply at send time (`campaign_schedule.is_premium`).

On 2026-12-28 that was 41 users. --include-premium and --include-no-push widen it.

Usage (from WeightApp-backend/):
    make plot-lapsed-cohort
    python scripts/plot_lapsed_tier_cohort.py --idle-days 21 --include-premium
"""

import argparse
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parent))

from campaign_schedule import is_premium, utc_now  # noqa: E402
from plot_user_lift_timelines import (  # noqa: E402
    OUTPUT_DIR,
    REGION,
    _overview_page,
    query_lift_sets,
    scan_subscription_plan,
    scan_user_properties,
    scan_users,
    table_name,
)
from report_subscription_status import NON_CUSTOMER_EMAILS, TEST_ACCOUNT_SUBSTRINGS  # noqa: E402


def sendable_push_users(dynamodb, env: str) -> set:
    """userIds with at least one apns-tokens row that is neither invalid nor logged out."""
    table = dynamodb.Table(table_name(env, "apns-tokens"))
    users, kw = set(), {"ProjectionExpression": "userId, invalid, loggedOut"}
    while True:
        resp = table.scan(**kw)
        for t in resp.get("Items", []):
            if not t.get("invalid") and not t.get("loggedOut"):
                users.add(t["userId"])
        if "LastEvaluatedKey" not in resp:
            return users
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", default="production", choices=["production", "staging"])
    parser.add_argument("--idle-days", type=float, default=14,
                        help="No set logged in this many days (default 14).")
    parser.add_argument("--include-premium", action="store_true", help="Keep users with Premium running.")
    parser.add_argument("--include-no-push", action="store_true", help="Keep users with no sendable push token.")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--no-open", action="store_true")
    args = parser.parse_args()

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    from matplotlib.backends.backend_pdf import PdfPages

    dynamodb = boto3.resource("dynamodb", region_name=REGION)
    users = [u for u in scan_users(dynamodb, args.env, TEST_ACCOUNT_SUBSTRINGS)
             if (u.get("email") or "").lower() not in NON_CUSTOMER_EMAILS]
    props = scan_user_properties(dynamodb, args.env)
    plans = scan_subscription_plan(dynamodb, args.env)
    push = sendable_push_users(dynamodb, args.env)
    grants = dynamodb.Table(table_name(args.env, "entitlement-grants"))

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff = now - timedelta(days=args.idle_days)
    counts = {"real": len(users), "unlocked": 0, "idle": 0, "push": 0, "free": 0}
    cohort = []
    for u in users:
        info = props.get(u["userId"], {})
        if not info.get("tier"):
            continue
        counts["unlocked"] += 1
        sets = query_lift_sets(dynamodb, args.env, u["userId"])
        if sets and sets[-1]["date"] >= cutoff:
            continue
        counts["idle"] += 1
        has_push = u["userId"] in push
        if not has_push and not args.include_no_push:
            continue
        counts["push"] += 1
        if not args.include_premium and is_premium(grants, u["userId"], utc_now()):
            continue
        counts["free"] += 1
        u.update(sets=sets, tier_unlocked=True, has_apns=has_push, app_version=info.get("version"),
                 plan=plans.get(u["userId"]), bodyweight=info.get("bodyweight"), sex=info.get("sex"))
        cohort.append(u)

    print(f"[{args.env}] real {counts['real']} -> tier unlocked {counts['unlocked']} -> "
          f"no set in {args.idle_days:g}d {counts['idle']} -> "
          f"{'any push' if args.include_no_push else 'push token'} {counts['push']} -> "
          f"{'any plan' if args.include_premium else 'not premium'} {counts['free']}")
    if not cohort:
        print("Nothing to plot.")
        return 0

    filters = [f"no set in {args.idle_days:g} days"]
    if not args.include_no_push:
        filters.append("push token")
    if not args.include_premium:
        filters.append("not Premium")
    total = sum(len(u["sets"]) for u in cohort)
    out = args.out or (OUTPUT_DIR / f"lapsed_tier_cohort_{args.env}.pdf")
    out.parent.mkdir(parents=True, exist_ok=True)
    with PdfPages(out) as pdf:
        _overview_page(
            pdf, cohort, now, plt, mdates,
            title=f"Tier Unlocked, Then Quiet  ·  {args.env}",
            subtitle=f"{len(cohort)} users: starting tier unlocked, {', '.join(filters)}  ·  "
                     f"{total} sets between them, most recently active first",
        )
    print(f"Done -> {out}")
    if not args.no_open:
        subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", str(out)], check=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
