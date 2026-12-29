#!/usr/bin/env python3
"""
Send one copy of every email design to one inbox, to look at them. DRY RUN UNLESS --commit.

Renders with the email Lambda's own code (`services/email/lambda/utils`), the deployed templates
from the environment's templates bucket, and the deployed Lambda's own settings, so what arrives
is what a real send would produce. Two differences, both on purpose:

  * EVERY DESIGN IS SENT, whatever the account. Preconditions (Premium, first app version) are
    skipped and the template is chosen explicitly, so both welcome prices arrive even though a
    real account only ever gets one of them.
  * NOTHING IS COUNTED. No configuration set (so CloudWatch campaign metrics stay clean), no
    `email-log` row, no send-once marker. Subjects are the real ones, with no prefix.

Dates are shown as if the account had signed up just now, so "ENDS ..." reads as a live offer.
The unsubscribe links are real, signed for the account you name: clicking one really does
change that account's email preferences.

Usage (from WeightApp-backend/):
    python scripts/send_email_previews.py --env staging --email zach+2026120601@anthroverse.io
    python scripts/send_email_previews.py --env staging --email zach+2026120601@anthroverse.io --commit
    ... --only last-call --only welcome-premium      # a subset
    ... --to someone@else.io                         # deliver somewhere other than the account
"""

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key

REPO_ROOT = Path(__file__).resolve().parent.parent
# The Lambda's own code, imported exactly as the function imports it.
sys.path.insert(0, str(REPO_ROOT / "services" / "email" / "lambda"))

REGION = "us-west-1"

# (label, email type, template). Every design the email service can send to a user.
PREVIEWS = [
    ("welcome-5999", "welcome", "welcome"),
    ("welcome-4999", "welcome", "welcome-4999"),
    ("welcome-free", "welcome", "welcome-free"),
    ("last-call", "last-call", "last-call"),
    ("welcome-premium", "welcome-premium", "welcome-premium"),
    ("meet-the-new", "meet-the-new", "meet-the-new"),
    ("early-member-price", "early-member-price", "early-member-price"),
    ("early-member-last-call", "early-member-last-call", "early-member-last-call"),
    ("tier-nudge", "tier-nudge", "welcome-free"),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env", default="staging", choices=["staging", "production"])
    parser.add_argument("--email", required=True, help="The account whose data and links to use.")
    parser.add_argument("--to", help="Deliver here instead of the account's own address.")
    parser.add_argument("--only", action="append", default=[],
                        help=f"Label to send (repeatable): {', '.join(p[0] for p in PREVIEWS)}")
    parser.add_argument("--commit", action="store_true", help="Actually send.")
    args = parser.parse_args()

    previews = [p for p in PREVIEWS if not args.only or p[0] in args.only]
    if not previews:
        print(f"Nothing matches --only {args.only}", file=sys.stderr)
        return 2

    # The deployed function's settings: bucket, tables, sender, URLs, the unsubscribe key's name.
    session = boto3.Session(region_name=REGION)
    function = f"liftthebull-{args.env}-email-processing"
    env_vars = session.client("lambda").get_function_configuration(
        FunctionName=function)["Environment"]["Variables"]
    for name, value in env_vars.items():
        os.environ.setdefault(name, value)
    os.environ.setdefault("AWS_DEFAULT_REGION", REGION)

    from utils import email_types, render, stores  # noqa: E402 - needs the env above
    from utils import unsubscribe_tokens as tokens  # noqa: E402

    users = session.resource("dynamodb").Table(os.environ["USERS_TABLE_NAME"])
    found = users.query(IndexName="emailAddress-index",
                        KeyConditionExpression=Key("emailAddress").eq(args.email.strip().lower())
                        ).get("Items", [])
    if not found:
        print(f"No {args.env} account with address {args.email}", file=sys.stderr)
        return 1
    user_id = found[0]["userId"]
    user = stores.get_user(user_id)
    props = stores.get_user_properties(user_id)
    recipient = args.to or user.get("emailAddress")

    # As if signed up now, so the offer dates are in the future.
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000")
    deadline = email_types.intro_deadline_text(now_iso, props.get("timezone"))
    ctx = email_types.RenderContext(
        user_id=user_id, user={**user, "createdDatetime": now_iso}, user_properties=props,
        premium_lookup=lambda: False,
        first_grant_lookup=lambda: stores.first_grant_start(user_id),
    )

    print(f"{args.env}: account {args.email} ({user_id})")
    print(f"  sending to {recipient}, no configuration set, nothing logged")
    for label, email_type, template in previews:
        print(f"  {email_type:<16} template {template}")
    if not args.commit:
        print("\nDry run — nothing sent. Add --commit.")
        return 0

    ses = session.client("ses")
    for label, email_type, template in previews:
        spec = email_types.get(email_type)
        token = tokens.sign(user_id, spec.category)
        preferences_url = f"{os.environ['WEBSITE_BASE_URL']}/email/preferences?t={token}"
        values = {
            "UNSUBSCRIBE_URL": preferences_url, "PREFERENCES_URL": preferences_url,
            **spec.variables(ctx),
            "INTRO_DEADLINE": deadline, "INTRO_DEADLINE_UPPER": deadline.upper(),
        }
        body = render.with_footer(render.fill(render.load_template(template), values), None)
        text = render.load_text_template(template)
        raw = render.build_message(
            sender=os.environ["SENDER_EMAIL"], recipient=recipient,
            subject=spec.subject_for(template), body_html=body,
            body_text=render.fill(text, values) if text else None,
            one_click_url=None,
        )
        resp = ses.send_raw_email(Source=os.environ["SENDER_EMAIL"], Destinations=[recipient],
                                  RawMessage={"Data": raw})
        print(f"  sent {label:<16} {resp.get('MessageId')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
