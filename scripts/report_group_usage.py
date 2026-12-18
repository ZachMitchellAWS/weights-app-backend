#!/usr/bin/env python3
"""Who is actually using exercise groups.

Written to answer one question before the Lift tab was stapled to "Your Lifts": if the group
picker stops being prominent, how many people does that affect? The answer the first time was
9 users out of 728, with 24 custom groups between them -- small enough to justify demoting the
feature, large enough that deleting their data would have been wrong.

NO CLIENT TELEMETRY IS NEEDED FOR THIS. `lastModifiedDatetime` is already on every group row, so
recency is answerable retroactively and for users who have long since stopped opening the app.
An Amplitude event would only have started counting from the day it shipped.

What it reports:

  * how many users have group rows at all, and how many have each built-in preset
  * how many have "Your Lifts", which is the rollout number -- it should climb from 0 toward the
    total as clients upgrade, and is the single best signal that the seeding path is working
  * how many have custom groups, how many groups each, and how recently they were touched

READ-ONLY. A DynamoDB scan and nothing else; it never writes.

    workon liftthebull-backend
    python scripts/report_group_usage.py --env production
    python scripts/report_group_usage.py --env production --active-days 14
"""

import argparse
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import boto3
from botocore.exceptions import ClientError, NoCredentialsError

# Run as `python scripts/report_group_usage.py` from the repo root, which puts `scripts/` on
# sys.path but not its parent -- so the package import below needs the parent added explicitly.
# Same note as `report_subscription_status.py`, for the same reason.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.plot_user_lift_timelines import (  # noqa: E402
    REGION,
    parse_dt,
    table_name,
)

# Reserved group ids, mirroring `ExerciseGroup.swift`. Hard-coded on purpose: these are fixed
# constants shared by every client and the backend, which is exactly what makes a scan like this
# meaningful. If a new built-in is added, add it here.
BUILT_IN_GROUPS = {
    "00000000-0000-0000-0002-000000000001": "Strength Tier",
    "00000000-0000-0000-0002-000000000002": "Deadlifts+",
    "00000000-0000-0000-0002-000000000003": "Squats+",
    "00000000-0000-0000-0002-000000000004": "Bench Press+",
    "00000000-0000-0000-0002-000000000005": "Barbell Rows+",
    "00000000-0000-0000-0002-000000000006": "OHP+",
    "00000000-0000-0000-0002-000000000007": "Your Lifts",
}
YOUR_LIFTS_ID = "00000000-0000-0000-0002-000000000007"

# The five strength-tier lifts, to tell "Your Lifts as seeded" from "Your Lifts with additions".
FUNDAMENTAL_IDS = {
    "00000000-0000-0000-0001-00000000000%d" % n for n in range(1, 6)
}


def pct(part, whole):
    """`45%`, or `-` when there is nothing to divide by. Keeps the zero-user case off the
    happy path instead of hiding a ternary inside a print."""
    return f"{100 * part / whole:.0f}%" if whole else "-"


def scan_groups(dynamodb, env):
    """Every non-deleted group row. Paginated -- the table is small but will not stay small."""
    table = dynamodb.Table(table_name(env, "groups"))
    rows, kwargs = [], {}
    while True:
        response = table.scan(**kwargs)
        rows.extend(response.get("Items", []))
        key = response.get("LastEvaluatedKey")
        if not key:
            return rows
        kwargs["ExclusiveStartKey"] = key


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", default="production", choices=["production", "staging"])
    parser.add_argument("--active-days", type=int, default=30,
                        help="a custom group touched within this many days counts as in use")
    parser.add_argument("--detail", action="store_true",
                        help="list each custom group, with size and age")
    args = parser.parse_args()

    dynamodb = boto3.resource("dynamodb", region_name=REGION)
    try:
        rows = scan_groups(dynamodb, args.env)
    except NoCredentialsError:
        sys.exit("No AWS credentials. Try `aws sso login`, or check AWS_PROFILE.")
    except ClientError as exc:
        sys.exit(f"DynamoDB scan failed: {exc}")

    live = [r for r in rows if not r.get("deleted", False)]
    users = {r["userId"] for r in live}
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    per_builtin = Counter()
    custom_by_user = defaultdict(list)
    your_lifts_total = your_lifts_extended = 0

    for row in live:
        gid = row.get("groupId", "")
        if gid in BUILT_IN_GROUPS:
            per_builtin[gid] += 1
            if gid == YOUR_LIFTS_ID:
                your_lifts_total += 1
                if set(row.get("exerciseIds") or []) - FUNDAMENTAL_IDS:
                    your_lifts_extended += 1
            continue

        touched = parse_dt(row.get("lastModifiedDatetime") or row.get("createdDatetime"))
        age = (now - touched).days if touched else None
        custom_by_user[row["userId"]].append(
            (row.get("name", "?"), len(row.get("exerciseIds") or []), age)
        )

    total = len(users)
    print(f"\n{args.env}: {len(live):,} live group rows across {total:,} users\n")

    print("  built-in groups")
    for gid, label in BUILT_IN_GROUPS.items():
        count = per_builtin.get(gid, 0)
        print(f"    {label:16} {count:5,} users  {pct(count, total):>5}")

    # THE ROLLOUT NUMBER. Your Lifts is created locally by `SeedService.seedGroups` on every
    # launch and queued for upsert, so this climbs toward the user total as clients upgrade.
    # Flat at zero after a release means the seeding or the queue drain is not running.
    rollout = pct(your_lifts_total, total)
    print(f"\n  Your Lifts rollout: {your_lifts_total:,} of {total:,} users  {rollout}")
    print(f"    with lifts added beyond the five: {your_lifts_extended:,}")

    custom_total = sum(len(v) for v in custom_by_user.values())
    print(f"\n  custom groups: {custom_total:,} across {len(custom_by_user):,} users"
          f"  {pct(len(custom_by_user), total)}")

    if custom_by_user:
        spread = Counter(len(v) for v in custom_by_user.values())
        # `n_users`, not `users` -- the outer name is the set of all user ids, and shadowing
        # it inside the comprehension reads as a bug even though it is scoped.
        print("    groups per user: "
              + ", ".join(f"{n}x{n_users}" for n, n_users in sorted(spread.items())))

        active = sum(
            1 for groups in custom_by_user.values()
            if any(age is not None and age <= args.active_days for _, _, age in groups)
        )
        print(f"    touched in the last {args.active_days} days: {active:,} users")

    if args.detail and custom_by_user:
        print("\n  detail")
        for user, groups in sorted(custom_by_user.items(), key=lambda kv: -len(kv[1])):
            print(f"    user {user[:8]}  {len(groups)} group(s)")
            for name, size, age in groups:
                when = f"{age}d ago" if age is not None else "unknown"
                print(f"       {name[:24]:26} {size:3} exercises   {when}")
    print()


if __name__ == "__main__":
    main()
