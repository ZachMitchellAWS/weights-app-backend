#!/usr/bin/env python3
"""Read in-app feedback for a user, or for everyone who has sent any.

READ ONLY. Touches the users and feedback tables and writes nothing.

There is no inbox and no notification when feedback arrives — `More -> Send Feedback` puts a row
in `{project}-{env}-feedback` and that is the end of it. So `--all` is the closest thing to
checking the mail, and is the reason this exists as a script rather than a one-off query.

OLDEST FIRST, DELIBERATELY. People correct and extend themselves across several submissions —
the last one is usually the actual request, and reading newest-first inverts the argument.

THE ADDRESS IS USUALLY NOT USABLE DIRECTLY. Sign in with Apple yields
`<opaque>@privaterelay.appleid.com`, which forwards only from a domain registered with Apple's
Sign in with Apple email relay. Mail from anywhere else is dropped with no bounce, so this flags
which kind of address each user has. See USER_FEEDBACK_REPLIES.md.

    python scripts/read_user_feedback.py <userId|email>
    python scripts/read_user_feedback.py --all --env production
"""

import argparse
import sys
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key

sys.path.insert(0, str(Path(__file__).resolve().parent))
from plot_user_lift_timelines import REGION, table_name  # noqa: E402

RELAY_SUFFIX = "privaterelay.appleid.com"


def resolve(ddb, env, needle):
    """Accept either a userId or an email address. Returns the user item, or None."""
    users = ddb.Table(table_name(env, "users"))

    if "@" not in needle:
        return users.get_item(Key={"userId": needle}).get("Item")

    target, kwargs = needle.lower(), {}
    while True:
        page = users.scan(**kwargs)
        for item in page.get("Items", []):
            if str(item.get("emailAddress", "")).lower() == target:
                return item
        if "LastEvaluatedKey" not in page:
            return None
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def submissions(ddb, env, user_id):
    table = ddb.Table(table_name(env, "feedback"))
    out, kwargs = [], {}
    while True:
        page = table.query(
            KeyConditionExpression=Key("userId").eq(user_id),
            ScanIndexForward=True,            # oldest first
            **kwargs,
        )
        out += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            return out
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def show(ddb, env, user):
    user_id = user["userId"]
    email = user.get("emailAddress") or "(none)"
    relay = email.lower().endswith(RELAY_SUFFIX)
    items = submissions(ddb, env, user_id)

    print(f"{user.get('fullName') or '(no name on record)'}  <{email}>")
    print(f"  userId  : {user_id}")
    print(f"  joined  : {user.get('createdDatetime')}")
    print(f"  address : {'APPLE PRIVATE RELAY — needs a registered sending domain'
                         if relay else 'direct, replyable from anywhere'}")
    print(f"  feedback: {len(items)} submission(s), oldest first")
    for n, item in enumerate(items, 1):
        print(f"\n  --- #{n}  {item.get('createdDatetime')}")
        for line in str(item.get("message", "")).splitlines():
            print(f"      {line}")
    print()
    return len(items)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("who", nargs="?", help="userId or email address")
    parser.add_argument("--all", action="store_true",
                        help="everyone who has ever submitted feedback")
    parser.add_argument("--env", default="production")
    args = parser.parse_args()

    if not args.who and not args.all:
        parser.error("give a userId or email, or pass --all")

    ddb = boto3.resource("dynamodb", region_name=REGION)

    if args.all:
        table = ddb.Table(table_name(args.env, "feedback"))
        ids, kwargs = [], {}
        while True:
            page = table.scan(ProjectionExpression="userId, createdDatetime", **kwargs)
            ids += page.get("Items", [])
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

        # Most recently heard from first — that is the queue you want to work.
        latest = {}
        for row in ids:
            uid = row["userId"]
            latest[uid] = max(latest.get(uid, ""), str(row.get("createdDatetime", "")))
        order = sorted(latest, key=lambda u: latest[u], reverse=True)

        print(f"{len(order)} user(s) have sent feedback in {args.env}, "
              f"most recent first\n{'=' * 70}\n")
        total = 0
        for uid in order:
            user = ddb.Table(table_name(args.env, "users")).get_item(
                Key={"userId": uid}).get("Item")
            if not user:
                print(f"(deleted user {uid} — feedback rows remain)\n")
                continue
            total += show(ddb, args.env, user)
        print(f"{'=' * 70}\n{total} submission(s) from {len(order)} user(s)")
        return

    user = resolve(ddb, args.env, args.who)
    if not user:
        sys.exit(f"no {args.env} user matching {args.who!r}")
    show(ddb, args.env, user)


if __name__ == "__main__":
    main()
