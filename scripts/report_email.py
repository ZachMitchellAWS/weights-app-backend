#!/usr/bin/env python3
"""
Email report. READ-ONLY.

What the email service did in a window, from its own tables:
  * send attempts from `email-log`, by type and outcome (delivered / skipped_* / failed_*)
  * what is still queued in `email-tasks`, by type and due bin
  * `email-suppressions` by reason, and `email-preferences` opt-outs by category

"delivered" here means SES ACCEPTED the message. Delivery, opens, bounces and complaints as
SES saw them are CloudWatch metrics per configuration set (`scripts/system_snapshot.py`, or the
SES console); bounces and complaints also land in `email-suppressions`, shown below.

Usage
-----
    # from WeightApp-backend/  (or: make email-report SINCE=...)
    python scripts/report_email.py                                   # last 7 days, production
    python scripts/report_email.py --since 2026-12-10T00:00:00 --env staging
"""

import argparse
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError, NoCredentialsError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.plot_user_lift_timelines import REGION, parse_dt, table_name  # noqa: E402


def _scan(table, **kwargs):
    items, k = [], dict(kwargs)
    while True:
        resp = table.scan(**k)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            return items
        k["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", default="production", choices=["production", "staging"])
    parser.add_argument("--since", help="UTC instant. Default: 7 days ago.")
    args = parser.parse_args()

    since = parse_dt(args.since) if args.since else \
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=7)
    since_key = since.strftime("%Y-%m-%dT%H:%M:%SZ")

    ddb = boto3.Session(region_name=REGION).resource("dynamodb")
    try:
        log = _scan(ddb.Table(table_name(args.env, "email-log")),
                    FilterExpression=Attr("sentAtTaskId").gte(since_key))
        queued = _scan(ddb.Table(table_name(args.env, "email-tasks")))
        supp = _scan(ddb.Table(table_name(args.env, "email-suppressions")))
        prefs = _scan(ddb.Table(table_name(args.env, "email-preferences")))
    except NoCredentialsError:
        print("No AWS credentials found.", file=sys.stderr)
        return 1
    except ClientError as e:
        print(f"DynamoDB error: {e}", file=sys.stderr)
        return 1

    print(f"\nEmail report — {args.env} — since {since:%Y-%m-%d %H:%M} UTC\n")

    # Send-once markers (`once#<type>` sort keys, see utils/email_log.claim_once) are guards, not
    # send attempts; their sort keys also sort after every timestamp, so the filter keeps them.
    log = [r for r in log if not str(r.get("sentAtTaskId", "")).startswith("once#")]

    print(f"Send attempts ({len(log)})")
    # By template too: one type can have several designs (the welcome at $59.99 and $49.99).
    by = Counter((r.get("emailType"), r.get("template") or "", r.get("outcome")) for r in log)
    for (etype, template, outcome), n in sorted(by.items()):
        label = f"{etype} ({template})" if template and template != etype else etype
        print(f"  {label:<36} {outcome:<24} {n:>5}")
    if not log:
        print("  none")

    print(f"\nQueued ({len(queued)})")
    q = Counter((t.get("emailType"), t["dueAtTaskId"].split("#")[0]) for t in queued)
    for (etype, due), n in sorted(q.items(), key=lambda kv: kv[0][1]):
        print(f"  {etype:<24} due {due}  {n:>5}")
    if not queued:
        print("  none")

    print(f"\nSuppressed addresses ({len(supp)})")
    for reason, n in Counter(s.get("reason") for s in supp).most_common():
        print(f"  {reason:<24} {n:>5}")

    opted = Counter()
    for p in prefs:
        if p.get("optedOutAll") is True:
            opted["(all)"] += 1
        for c in (p.get("optedOut") or {}):
            opted[c] += 1
    print(f"\nOpt-outs ({len(prefs)} users with a preferences row)")
    for c, n in opted.most_common():
        print(f"  {c:<24} {n:>5}")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
