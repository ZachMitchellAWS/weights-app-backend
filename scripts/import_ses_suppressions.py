#!/usr/bin/env python3
"""
Copy SES's account-level suppression list into `email-suppressions`. DRY RUN unless --commit.

Before the feedback topic existed, the only record of undeliverable addresses was SES's own
account-level list. SES still enforces it, but the app cannot see it — so a scheduled-email review
would count those users as reachable. This brings them across once.

ONLY ADDRESSES THAT BELONG TO A LIFT THE BULL USER are imported. The SES list is ACCOUNT-wide
and this AWS account also sends for another project; its entries are not ours to record.

Idempotent: re-running refreshes `lastAt` and keeps `firstAt`.

Usage
-----
    # from WeightApp-backend/
    python scripts/import_ses_suppressions.py --env staging
    python scripts/import_ses_suppressions.py --env production --commit
"""

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError, NoCredentialsError

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from scripts.plot_user_lift_timelines import REGION, table_name  # noqa: E402

EMAIL_INDEX = "emailAddress-index"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", default="production", choices=["production", "staging"])
    parser.add_argument("--commit", action="store_true")
    args = parser.parse_args()

    session = boto3.Session(region_name=REGION)
    sesv2 = session.client("sesv2")
    ddb = session.resource("dynamodb")
    users_t = ddb.Table(table_name(args.env, "users"))
    supp_t = ddb.Table(table_name(args.env, "email-suppressions"))

    try:
        entries, token = [], None
        while True:
            kwargs = {"NextToken": token} if token else {}
            resp = sesv2.list_suppressed_destinations(**kwargs)
            entries.extend(resp.get("SuppressedDestinationSummaries", []))
            token = resp.get("NextToken")
            if not token:
                break

        matched = []
        for e in entries:
            address = e["EmailAddress"].strip().lower()
            # The users table stores addresses as entered; Apple relay and most others are
            # already lower-case. Try both spellings rather than scanning the table.
            hits = []
            for candidate in {address, e["EmailAddress"]}:
                hits = users_t.query(IndexName=EMAIL_INDEX,
                                     KeyConditionExpression=Key("emailAddress").eq(candidate)
                                     ).get("Items", [])
                if hits:
                    break
            if hits:
                matched.append((address, e, hits[0]["userId"]))
    except NoCredentialsError:
        print("No AWS credentials found.", file=sys.stderr)
        return 1
    except ClientError as e:
        print(f"AWS error: {e}", file=sys.stderr)
        return 1

    print(f"\nSES account suppression list: {len(entries)} address(es); "
          f"{len(matched)} belong to {args.env} users.")
    for address, e, user_id in matched:
        print(f"  {e['Reason']:<10} {e['LastUpdateTime']:%Y-%m-%d}  user {user_id}")

    if not args.commit:
        print("\nDry run — nothing written. Add --commit.")
        return 0

    for address, e, user_id in matched:
        at = e["LastUpdateTime"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        supp_t.update_item(
            Key={"emailAddress": address},
            UpdateExpression=("SET #reason = :reason, lastAt = :now, firstAt = if_not_exists(firstAt, :at), "
                              "#source = :source, userId = :uid"),
            ExpressionAttributeNames={"#reason": "reason", "#source": "source"},
            ExpressionAttributeValues={
                ":reason": e["Reason"].lower(),
                ":now": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                ":at": at,
                ":source": "ses-account-list",
                ":uid": user_id,
            },
        )
    print(f"\nImported {len(matched)} suppression(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
