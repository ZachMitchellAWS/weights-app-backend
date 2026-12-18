"""Conversion by iOS release: which release was live when people signed up, and how many bought.

Read-only. Scans users, user-properties and entitlement-grants (production by default) and
prints:

  1. A cohort table: every signup is assigned to the release that was live when the account was
     created, with how many of that cohort ever started a subscription (trial or paid), how
     many did so within 72 hours of sign-up (the onboarding paywall's window), and how many
     ever PAID (a grant of 28+ days: a converted trial or a direct purchase). Each rate carries
     a 95% Wilson interval, because most cohorts are small enough that the point estimate alone
     misleads.
  2. Every purchaser: sign-up time, first purchase time, product, and the app version they were
     on when they bought — or, where that cannot be known, the release that was live then.

HOW "VERSION AT PURCHASE" IS DECIDED, best evidence first:
  * `firstAppVersion` (written once at account creation; absent for accounts created before
    it shipped in 1.1.6) when the first purchase came within 72h of sign-up. People do not
    usually update the app in their first three days, so it is the version they bought on.
    Marked `first`.
  * Otherwise the newest release live at the purchase time, from the git tags. Marked `live`.
    That is the release a user who keeps the app updated would have had — an upper bound,
    not a fact.

RELEASE DATES come from the iOS repo's tags. A tag is made at submission, so the App Store
availability usually lagged by a day or two. Where `firstAppVersion` data exists, the first
production sign-up on each version is printed alongside, which is when it actually went live.

EXCLUSIONS are the owner's own accounts and the shared list's non-customers. NOT a bare "zach":
that matches a real paying customer named Zachary (see `report_subscription_status.py`).

    python scripts/report_conversion_by_release.py
    python scripts/report_conversion_by_release.py --env staging
"""

import argparse
import math
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.plot_user_lift_timelines import (  # noqa: E402
    DEFAULT_NAME_EXCLUSIONS,
    REGION,
    parse_dt,
    scan_users,
    table_name,
)

EXCLUSIONS = ["zach+", "zachmitchell002", "zmitc002", "review", "marymitchell1212", "tjalves57"]
IOS_REPO = Path(__file__).resolve().parent.parent.parent / "WeightApp"
PAID_MIN_DAYS = 28
WINDOW = timedelta(hours=72)


def release_tags():
    """[(naive-UTC datetime, "1.1.3")] oldest first, from the iOS repo's `v*` tags."""
    out = subprocess.run(
        ["git", "-C", str(IOS_REPO), "tag", "-l", "v*", "--sort=creatordate",
         "--format=%(creatordate:iso-strict) %(refname:short)"],
        capture_output=True, text=True, check=True).stdout
    tags = []
    for line in out.splitlines():
        when, name = line.split()
        dt = datetime.fromisoformat(when).astimezone(timezone.utc).replace(tzinfo=None)
        if name.startswith("v0."):
            continue  # pre-launch
        tags.append((dt, name[1:].removesuffix(".0") if name.count(".") == 3 else name[1:]))
    return tags


def live_at(tags, when):
    live = None
    for dt, name in tags:
        if dt <= when:
            live = name
    return live or "pre-1.0.0"


def wilson(k, n, z=1.96):
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def scan(dynamodb, env, suffix):
    table = dynamodb.Table(table_name(env, suffix))
    items, kw = [], {}
    while True:
        r = table.scan(**kw)
        items += r["Items"]
        if "LastEvaluatedKey" not in r:
            return items
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def pct(k, n):
    if not n:
        return "    –           "
    lo, hi = wilson(k, n)
    return f"{100 * k / n:5.1f}% [{100 * lo:4.1f}–{100 * hi:4.1f}]"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", default="production")
    args = ap.parse_args()

    db = boto3.resource("dynamodb", region_name=REGION)
    users = [u for u in scan_users(db, args.env, EXCLUSIONS, DEFAULT_NAME_EXCLUSIONS) if u["created"]]
    props = {p["userId"]: p for p in scan(db, args.env, "user-properties")}
    grants = defaultdict(list)
    for g in scan(db, args.env, "entitlement-grants"):
        if g.get("transactionEnvironment") != "Sandbox":
            grants[g["userId"]].append(g)
    tags = release_tags()
    now = datetime.utcnow()

    # Actual go-live per version, where firstAppVersion exists.
    first_seen = {}
    for u in users:
        v = props.get(u["userId"], {}).get("firstAppVersion")
        if v and (v not in first_seen or u["created"] < first_seen[v]):
            first_seen[v] = u["created"]

    cohorts = defaultdict(lambda: {"n": 0, "any": 0, "w72": 0, "paid": 0, "young": 0})
    buyers = []
    for u in users:
        uid = u["userId"]
        release = live_at(tags, u["created"])
        c = cohorts[release]
        c["n"] += 1
        if now - u["created"] < WINDOW:
            c["young"] += 1
        gs = sorted(grants.get(uid, []), key=lambda g: str(g.get("startUtc")))
        if not gs:
            continue
        first = gs[0]
        bought = parse_dt(first.get("startUtc"))
        paid = any((parse_dt(g.get("endUtc")) - parse_dt(g.get("startUtc"))).days >= PAID_MIN_DAYS
                   for g in gs if g.get("endUtc") and g.get("startUtc"))
        c["any"] += 1
        c["paid"] += paid
        within = bought - u["created"] <= WINDOW
        c["w72"] += within
        fv = props.get(uid, {}).get("firstAppVersion")
        if fv and within:
            version, how = fv, "first"
        else:
            version, how = live_at(tags, bought), "live"
        buyers.append({
            "created": u["created"], "bought": bought, "lag": bought - u["created"],
            "product": first.get("productId", "").replace("com.weightapp.premium.", ""),
            "paid": paid, "version": version, "how": how, "cohort": release,
            "lapsed": max(parse_dt(g.get("endUtc")) for g in gs) <= now,
        })

    print(f"\n{args.env}: {len(users)} users after exclusions, {len(buyers)} ever subscribed "
          f"(sandbox grants ignored).\n")
    print("RELEASES (tag date = submission; 'first signup' = first account created on it)")
    for dt, name in tags:
        fs = first_seen.get(name)
        print(f"  {name:8} tagged {dt:%Y-%m-%d}   first signup {fs:%Y-%m-%d %H:%M} UTC" if fs
              else f"  {name:8} tagged {dt:%Y-%m-%d}")

    print("\nCOHORTS by release live at sign-up — rates with 95% Wilson interval")
    print(f"  {'release':9} {'signups':>7}  {'subscribed ever':>24}  {'within 72h':>24}  {'paid ever':>24}")
    order = ["pre-1.0.0"] + [n for _, n in tags]
    for name in order:
        c = cohorts.get(name)
        if not c:
            continue
        note = f"  ({c['young']} still inside 72h)" if c["young"] else ""
        print(f"  {name:9} {c['n']:7}  {c['any']:3} {pct(c['any'], c['n'])}  {c['w72']:3} {pct(c['w72'], c['n'])}"
              f"  {c['paid']:3} {pct(c['paid'], c['n'])}{note}")

    print("\nPURCHASERS (UTC). version: first = firstAppVersion at sign-up, live = newest release then")
    print(f"  {'signed up':16}  {'first purchase':16}  {'lag':>7}  {'product':13} {'version':8} {'how':5} "
          f"{'paid':4} {'lapsed'}")
    for b in sorted(buyers, key=lambda b: b["bought"]):
        lag = b["lag"]
        lag_s = f"{lag.total_seconds() / 3600:5.1f}h" if lag < timedelta(days=2) else f"{lag.days:5}d"
        print(f"  {b['created']:%Y-%m-%d %H:%M}  {b['bought']:%Y-%m-%d %H:%M}  {lag_s:>7}  {b['product']:13} "
              f"{b['version']:8} {b['how']:5} {'yes' if b['paid'] else '':4} {'yes' if b['lapsed'] else ''}")


if __name__ == "__main__":
    main()
