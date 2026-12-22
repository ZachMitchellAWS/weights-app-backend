#!/usr/bin/env python3
"""
Queue an email type for a set of users. REVIEW FIRST, WRITE ONLY ON --commit.

The manual producer for the email queue (`services/email`), alongside the system one (auth's
sign-up series). Writes task rows with the Lambda's own `utils.tasks.build_task`, so binning and
sharding are byte-identical to what the sweeper queries.

THE DEFAULT RUN WRITES NOTHING. It prints who would get the email, and who was left out and why,
then stops. This mails real people; the safe mode is the one you get by forgetting a flag.

Selection
---------
  --user-id <uuid> (repeatable)          exactly these users (exclusion list NOT applied)
  --created-since / --created-until      users created in a window (UTC, half-open)
  --all-users                            everyone
Then, for the window and --all-users forms, the narrow test-account exclusion list from
report_subscription_status is applied.

Always dropped, and reported
----------------------------
  * no email address
  * address in `email-suppressions` (hard bounce / complaint)
  * opted out of the type's category, or of everything (content types only)
  * already holds a pending task of this type

The Lambda repeats the suppression, opt-out and precondition checks at send time — this script's
filtering is for an honest review, not the safety net.

Testing on staging
------------------
  --send-now-to <address>   With exactly one --user-id: send immediately via SEND_NOW, to this
                            address instead of the user's own. For the SES mailbox simulator:
                            success@ / bounce@ / complaint@simulator.amazonses.com.

Usage
-----
    # from WeightApp-backend/
    python scripts/schedule_emails.py --type sample-content --env staging --user-id <uuid>
    python scripts/schedule_emails.py --type sample-content --env staging --user-id <uuid> --commit
    python scripts/schedule_emails.py --type sample-content --env staging --user-id <uuid> \\
        --send-now-to bounce@simulator.amazonses.com --commit
    python scripts/schedule_emails.py --type <type> --created-since 2026-12-01T00:00:00 \\
        --due 2026-12-15T17:00:00

The existing-user campaign: two emails, in this order
-----------------------------------------------------
1. `meet-the-new`, "Meet the new Lift the Bull": no price, asks them to update. Goes to Premium
   users too.
2. `early-member-price`, "Early members get $49.99 a year": the offer that ends Jan 5. Premium
   users are skipped at send time.

Two campaigns have their own scripts (shared helpers in `scripts/campaign_schedule.py`):
`scripts/schedule_no_subscription_email.py` for `tier-nudge`, and `scripts/schedule_meet_the_new.py`, which
selects by app version
(before 1.2.0, or none on record), keeps premium users only if they trained in the last 7 days,
and spreads each user's send over a local-time window. The offer, by account age, the same cutoff
the app uses for the offer that ends Jan 5 (`IntroOfferService.returningCutoff`):

    python scripts/schedule_emails.py --type early-member-price --env production \\
        --created-until 2026-12-09T15:30:00 --due <later UTC instant>    # review, then --commit
"""

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError, NoCredentialsError

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
# The email utils are Lambda code — add its own root so `utils.*` resolves as it does inside the
# function. Inserted first, so it wins over any other `utils` on the path.
sys.path.insert(0, str(REPO_ROOT / "services" / "email" / "lambda"))

from scripts.plot_user_lift_timelines import REGION, parse_dt, table_name  # noqa: E402
from scripts.report_subscription_status import (  # noqa: E402
    NON_CUSTOMER_EMAILS,
    TEST_ACCOUNT_SUBSTRINGS,
)
from utils import email_types  # noqa: E402
from utils.tasks import bin_for, build_task  # noqa: E402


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
    parser.add_argument("--type", required=True, help="Email type key (see email_types.REGISTRY).")
    parser.add_argument("--env", default="production", choices=["production", "staging"])
    parser.add_argument("--user-id", action="append", default=[])
    parser.add_argument("--created-since")
    parser.add_argument("--created-until")
    parser.add_argument("--all-users", action="store_true")
    parser.add_argument("--due", help="UTC instant the email is due. Default: the next sweep.")
    parser.add_argument("--send-now-to", help="Staging test: send now to this address instead.")
    parser.add_argument("--commit", action="store_true", help="Actually write / send.")
    args = parser.parse_args()

    spec = email_types.get(args.type)
    if spec is None:
        print(f"Unknown email type {args.type!r}. Known: {', '.join(email_types.REGISTRY)}",
              file=sys.stderr)
        return 2
    if spec.staging_only and args.env == "production":
        print(f"{args.type} is staging-only.", file=sys.stderr)
        return 2
    if not (args.user_id or args.created_since or args.all_users):
        print("Choose recipients: --user-id, --created-since, or --all-users.", file=sys.stderr)
        return 2
    if args.send_now_to and len(args.user_id) != 1:
        print("--send-now-to needs exactly one --user-id.", file=sys.stderr)
        return 2

    due = parse_dt(args.due) if args.due else datetime.now(timezone.utc).replace(tzinfo=None)
    if args.due and due is None:
        print(f"Could not parse --due {args.due!r}", file=sys.stderr)
        return 2

    session = boto3.Session(region_name=REGION)
    ddb = session.resource("dynamodb")
    users_t = ddb.Table(table_name(args.env, "users"))
    tasks_t = ddb.Table(table_name(args.env, "email-tasks"))
    prefs_t = ddb.Table(table_name(args.env, "email-preferences"))
    supp_t = ddb.Table(table_name(args.env, "email-suppressions"))

    try:
        if args.send_now_to:
            payload = {"invocationType": "SEND_NOW", "userId": args.user_id[0],
                       "emailAddress": args.send_now_to, "emailType": args.type}
            print(f"SEND_NOW {args.type} for {args.user_id[0]} -> {args.send_now_to}")
            if not args.commit:
                print("\nDry run — nothing sent. Add --commit.")
                return 0
            resp = session.client("lambda").invoke(
                FunctionName=table_name(args.env, "email-processing"),
                Payload=json.dumps(payload).encode("utf-8"),
            )
            print(json.loads(resp["Payload"].read() or b"{}"))
            return 0

        # -------- candidates
        if args.user_id:
            users = [users_t.get_item(Key={"userId": u}).get("Item") or {"userId": u}
                     for u in args.user_id]
        else:
            users = _scan(users_t, ProjectionExpression="userId, emailAddress, createdDatetime")
            since = parse_dt(args.created_since) if args.created_since else None
            until = parse_dt(args.created_until) if args.created_until else None

            def created(u):
                return parse_dt(u.get("createdDatetime") or "")

            users = [u for u in users
                     if not any(s in (u.get("emailAddress") or "").lower() for s in TEST_ACCOUNT_SUBSTRINGS)
                     and (u.get("emailAddress") or "").lower() not in NON_CUSTOMER_EMAILS
                     and (since is None or (created(u) and created(u) >= since))
                     and (until is None or (created(u) and created(u) < until))]

        suppressed = {i["emailAddress"] for i in _scan(supp_t, ProjectionExpression="emailAddress")}
        prefs = {i["userId"]: i for i in _scan(prefs_t)}

        chosen, dropped = [], Counter()
        for u in users:
            uid = u["userId"]
            address = (u.get("emailAddress") or "").strip().lower()
            if not address:
                dropped["no address"] += 1
                continue
            if address in suppressed:
                dropped["suppressed (bounce/complaint)"] += 1
                continue
            p = prefs.get(uid) or {}
            if not spec.is_transactional and (
                    p.get("optedOutAll") is True or spec.category in (p.get("optedOut") or {})):
                dropped["unsubscribed"] += 1
                continue
            pending = tasks_t.query(IndexName="userId-index",
                                    KeyConditionExpression=Key("userId").eq(uid),
                                    ProjectionExpression="emailType").get("Items", [])
            if any(t.get("emailType") == args.type for t in pending):
                dropped["already queued"] += 1
                continue
            chosen.append(u)
    except NoCredentialsError:
        print("No AWS credentials found.", file=sys.stderr)
        return 1
    except ClientError as e:
        print(f"AWS error: {e}", file=sys.stderr)
        return 1

    print(f"\n{args.type} ({spec.category}) — {args.env} — due bin {bin_for(due)} UTC")
    print(f"  candidates {len(users)}  ->  queue {len(chosen)}")
    for reason, n in dropped.most_common():
        print(f"  dropped: {reason:<32} {n}")
    for u in chosen[:50]:
        print(f"    {u['userId']}  created {(u.get('createdDatetime') or '?')[:10]}")
    if len(chosen) > 50:
        print(f"    … and {len(chosen) - 50} more")

    if not args.commit:
        print("\nDry run — nothing written. Add --commit to queue these.")
        return 0

    with tasks_t.batch_writer() as batch:
        for u in chosen:
            batch.put_item(Item=build_task(u["userId"], args.type, due))
    print(f"\nQueued {len(chosen)} task(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
