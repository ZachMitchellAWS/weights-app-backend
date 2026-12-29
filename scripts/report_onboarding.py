#!/usr/bin/env python3
"""
Onboarding engagement report. READ-ONLY.

One row per user created in a window: which app version they started on, whether they finished
onboarding, and what they did at each step that leaves a trace in the backend — then a funnel
over the same users.

What each column is evidence of
-------------------------------
The 1.2.0 onboarding runs: five lifts -> LIFT SELECTION -> milestones -> BODY PROFILE (sex,
bodyweight) -> session intent -> SESSION REMINDER (the push-permission ask). Onboarding happens
BEFORE the account exists; its choices are synced up afterwards, which is why a user's Your
Lifts group can carry a timestamp earlier than the user itself.

  LIFTS   The Your Lifts group (`groups`, groupId ...0002-000000000007). Five is the strength-
          tier floor; anything beyond is what they picked. Users on a version before the lift
          step shipped (1.2.0) have no such group at all — shown as "no step (v1.1.x)", not as
          a skip.
  SEX/BW  `biologicalSex` and `bodyweight` on user-properties, written at the body-profile step.
          Can also be set later in More, so presence is "set by now", not "set in onboarding".
  PUSH    A sendable row in `apns-tokens` (not invalid, not logged out), falling back to the
          older `apnsDeviceToken` property. The onboarding ask is on the last screen, but the
          Progress tab asks too, so this is likewise "granted by now".
  DONE    `hasCompletedOnboarding`. Pushed once the flow finishes — absent means they stopped
          somewhere, or that the push has not landed yet.
  LIFT    `firstLiftTabSeenAt`: the user reached the Lift tab after onboarding, i.e. got past the
          post-onboarding paywall (`BodyMapPaywallView`, which has a close button) by closing it,
          buying, the welcome email's link, a notification or a relaunch. Only sent from 1.2.3, so users who started on an
          earlier version show "—" rather than "no".
  SETS    Lift sets logged since. Not onboarding, but the question onboarding exists to answer.

Exclusions are the narrow `TEST_ACCOUNT_SUBSTRINGS` from report_subscription_status, not the
activity chart's broad list — see the note there about the real customer named Zachary.

Usage
-----
    # from WeightApp-backend/  (or: make onboarding SINCE=...)
    python scripts/report_onboarding.py                                  # last 7 days
    python scripts/report_onboarding.py --since 2026-12-09T15:30:00.000  # UTC
    python scripts/report_onboarding.py --since 2026-12-01T00:00:00 --until 2026-12-08T00:00:00
    python scripts/report_onboarding.py --env staging

`--since` / `--until` are UTC instants on the user's `createdDatetime`, half-open
(`>= since`, `< until`) exactly as in report_subscription_status.
"""

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError, NoCredentialsError

# Same import arrangement as report_subscription_status: run from the repo root, which puts
# `scripts/` on sys.path but not its parent.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.plot_user_lift_timelines import (  # noqa: E402
    FUNDAMENTAL_NAMES_BY_ID,
    REGION,
    parse_dt,
    query_exercises,
    scan_users,
    table_name,
)
from scripts.report_subscription_status import (  # noqa: E402
    NON_CUSTOMER_EMAILS,
    REPORT_TIMEZONE,
    TEST_ACCOUNT_SUBSTRINGS,
    _local,
)

YOUR_LIFTS_GROUP_ID = "00000000-0000-0000-0002-000000000007"
FUNDAMENTAL_IDS = set(FUNDAMENTAL_NAMES_BY_ID)
# The first version whose onboarding has the lift-selection step.
LIFT_STEP_VERSION = (1, 2, 0)
# First version that sends `firstLiftTabSeenAt`.
LIFT_TAB_VERSION = (1, 2, 3)
DEFAULT_WINDOW_DAYS = 7


def _version_tuple(v):
    try:
        return tuple(int(p) for p in str(v).split("."))
    except (TypeError, ValueError):
        return None


def _query_all(table, user_id, **kwargs):
    items, qk = [], {"KeyConditionExpression": Key("userId").eq(user_id), **kwargs}
    while True:
        resp = table.query(**qk)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return items
        qk["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _count(table, user_id):
    total, qk = 0, {"KeyConditionExpression": Key("userId").eq(user_id), "Select": "COUNT"}
    while True:
        resp = table.query(**qk)
        total += resp.get("Count", 0)
        if "LastEvaluatedKey" not in resp:
            return total
        qk["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def build_row(ddb, env, user):
    uid = user["userId"]
    props_items = _query_all(ddb.Table(table_name(env, "user-properties")), uid)
    props = props_items[0] if props_items else {}

    first_version = props.get("firstAppVersion")
    groups = _query_all(ddb.Table(table_name(env, "groups")), uid)
    your_lifts = next((g for g in groups
                       if g.get("groupId") == YOUR_LIFTS_GROUP_ID and not g.get("deleted")), None)

    lifts_count, extras, lifts_note = None, [], ""
    if your_lifts is not None:
        ids = list(your_lifts.get("exerciseIds") or [])
        names = {k: v["name"] for k, v in query_exercises(ddb, env, uid).items()}
        lifts_count = len(ids)
        extras = [names.get(i) or FUNDAMENTAL_NAMES_BY_ID.get(i) or i[-6:]
                  for i in ids if i not in FUNDAMENTAL_IDS]
    else:
        vt = _version_tuple(first_version)
        lifts_note = (f"no step (v{first_version})" if vt and vt < LIFT_STEP_VERSION
                      else "MISSING")

    # Sendable = neither invalid nor logged out. `is not True` rather than `is False`, matching
    # the services: rows older than the always-present invariant may lack the flags.
    tokens = _query_all(ddb.Table(table_name(env, "apns-tokens")), uid)
    sendable = [t for t in tokens if t.get("invalid") is not True and t.get("loggedOut") is not True]
    push = "yes" if sendable else ("legacy" if props.get("apnsDeviceToken") else
                                   ("dead" if tokens else "no"))

    bodyweight = props.get("bodyweight")
    unit = props.get("weightUnit") or ""
    return {
        "user": user,
        "first_version": first_version or "?",
        "latest_version": props.get("latestAppVersion") or "?",
        "done": props.get("hasCompletedOnboarding") is True,
        "lift_tab": ("yes" if props.get("firstLiftTabSeenAt") else
                     ("no" if (_version_tuple(first_version) or (0,)) >= LIFT_TAB_VERSION else "—")),
        "lifts_count": lifts_count,
        "extras": extras,
        "lifts_note": lifts_note,
        "sex": props.get("biologicalSex"),
        "bodyweight": f"{float(bodyweight):g} {unit}".strip() if bodyweight is not None else None,
        "push": push,
        "sets": _count(ddb.Table(table_name(env, "lift-sets")), uid),
    }


def _pct(n, d):
    return f"{n}/{d} ({100 * n / d:.0f}%)" if d else f"{n}/0"


def print_report(rows, env, since, until, tz_name):
    window = f"{since:%Y-%m-%d %H:%M} UTC" + (f" → {until:%Y-%m-%d %H:%M} UTC" if until else " → now")
    print(f"\nOnboarding report — {env} — users created {window}  ({len(rows)} users)")
    print(f"Times shown in {tz_name}.\n")

    header = f"{'user':<9} {'created':<16} {'ver':<12} {'done':<5} {'lifts':<16} {'sex':<7} {'bodyweight':<11} {'push':<7} {'lift':<5} {'sets':>4}"
    print(header)
    print("-" * len(header))
    for r in rows:
        created = _local(r["user"]["created"], tz_name)
        ver = r["first_version"] if r["first_version"] == r["latest_version"] \
            else f"{r['first_version']}→{r['latest_version']}"
        lifts = r["lifts_note"] or (f"{r['lifts_count']} (+{len(r['extras'])})")
        print(f"{r['user']['userId'][:8]:<9} {created:%b %d %H:%M}    {ver:<12} "
              f"{'yes' if r['done'] else 'NO':<5} {lifts:<16} {r['sex'] or '—':<7} "
              f"{r['bodyweight'] or '—':<11} {r['push']:<7} {r['lift_tab']:<5} {r['sets']:>4}")
        if r["extras"]:
            print(f"{'':<9} + {', '.join(r['extras'])}")

    # Funnel. The lift step is judged only over users whose version HAS it.
    n = len(rows)
    eligible = [r for r in rows if r["lifts_count"] is not None or r["lifts_note"] == "MISSING"]
    print("\nFunnel")
    print(f"  completed onboarding     {_pct(sum(r['done'] for r in rows), n)}")
    print(f"  added lifts beyond five  {_pct(sum(bool(r['extras']) for r in eligible), len(eligible))}"
          f"   (of users on v{'.'.join(map(str, LIFT_STEP_VERSION))}+)")
    print(f"  set sex                  {_pct(sum(bool(r['sex']) for r in rows), n)}")
    print(f"  set bodyweight           {_pct(sum(bool(r['bodyweight']) for r in rows), n)}")
    print(f"  push token               {_pct(sum(r['push'] in ('yes', 'legacy') for r in rows), n)}")
    tracked = [r for r in rows if r["lift_tab"] != "—"]
    print(f"  reached Lift tab         {_pct(sum(r['lift_tab'] == 'yes' for r in tracked), len(tracked))}"
          f"   (of users on v{'.'.join(map(str, LIFT_TAB_VERSION))}+)")
    print(f"  logged a set             {_pct(sum(r['sets'] > 0 for r in rows), n)}")

    picks = {}
    for r in rows:
        for name in r["extras"]:
            picks[name] = picks.get(name, 0) + 1
    if picks:
        ranked = sorted(picks.items(), key=lambda kv: (-kv[1], kv[0]))
        print("\nExtra lifts picked: " + ", ".join(f"{k} ×{v}" for k, v in ranked))

    if any(r["lifts_note"] == "MISSING" for r in rows):
        print("\nMISSING = on a version with the lift step but no Your Lifts group. Worth a look.")
    print()


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", default="production", choices=["production", "staging"])
    parser.add_argument("--since", default=None,
                        help=f"UTC instant; users created at or after it. Default: "
                             f"{DEFAULT_WINDOW_DAYS} days ago.")
    parser.add_argument("--until", default=None, help="UTC instant; users created before it.")
    parser.add_argument("--exclude", nargs="*", default=TEST_ACCOUNT_SUBSTRINGS,
                        help="Email substrings to drop (default: owner test accounts only).")
    parser.add_argument("--timezone", default=REPORT_TIMEZONE, help="Display timezone.")
    args = parser.parse_args()

    def _bound(flag, raw):
        if not raw:
            return None
        parsed = parse_dt(raw)
        if parsed is None:
            print(f"Could not parse {flag} {raw!r}; expected ISO-8601 "
                  f"(e.g. 2026-12-09T15:30:00.000)", file=sys.stderr)
            raise SystemExit(2)
        return parsed

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    since = _bound("--since", args.since) or now - timedelta(days=DEFAULT_WINDOW_DAYS)
    until = _bound("--until", args.until)

    try:
        ddb = boto3.Session(region_name=REGION).resource("dynamodb")
        users = scan_users(ddb, args.env, args.exclude)
        users = [u for u in users
                 if (u.get("email") or "").lower() not in NON_CUSTOMER_EMAILS
                 and u["created"] and u["created"] >= since
                 and (until is None or u["created"] < until)]
        users.sort(key=lambda u: u["created"])
        rows = [build_row(ddb, args.env, u) for u in users]
    except NoCredentialsError:
        print("No AWS credentials found.", file=sys.stderr)
        return 1
    except ClientError as e:
        print(f"DynamoDB error: {e}", file=sys.stderr)
        return 1

    print_report(rows, args.env, since, until, args.timezone)
    return 0


if __name__ == "__main__":
    sys.exit(main())
