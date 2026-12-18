"""The email log — what we tried to send, and what happened.

Same contract as the notification log: EVERY ATTEMPT IS A ROW, including the ones that sent
nothing. "Why did this user not get that email" is the question it exists to answer, and a
suppressed address, an unsubscribe, a cancelled precondition and an SES error each call for a
different response — `outcome` is what tells them apart.

NO EMAIL ADDRESSES. Rows are keyed by `userId`; the address is looked up when needed. This
table is read casually during triage and has no reason to hold contact details. A send with
no known user (a legacy SEND_NOW that only carried an address) is keyed by a short hash of the
address instead, so it can still be correlated without being readable.
"""

import hashlib
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import boto3

DELIVERED = "delivered"                            # SES accepted it (delivery itself is SES's event)
SKIPPED_UNKNOWN_TYPE = "skipped_unknown_type"      # task names a type that is not registered
SKIPPED_NO_ADDRESS = "skipped_no_address"          # user has no email address (or no user)
SKIPPED_SUPPRESSED = "skipped_suppressed"          # hard bounce or complaint on this address
SKIPPED_UNSUBSCRIBED = "skipped_unsubscribed"      # user opted out of this category
SKIPPED_PRECONDITION = "skipped_precondition"      # the user no longer needs this email
FAILED_TRANSIENT = "failed_transient"              # throttled / SES 5xx — retried next sweep
FAILED_PERMANENT = "failed_permanent"              # will never work as-is (bad template, rejected)

LOG_RETENTION_DAYS = 180

_dynamodb = None


def _table():
    global _dynamodb
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb")
    name = os.environ.get("EMAIL_LOG_TABLE_NAME")
    if not name:
        raise ValueError("EMAIL_LOG_TABLE_NAME environment variable not set")
    return _dynamodb.Table(name)


def address_key(email_address: str) -> str:
    """Stand-in partition key for a send with no userId. Not reversible, stable per address."""
    digest = hashlib.sha256(email_address.strip().lower().encode("utf-8")).hexdigest()[:16]
    return f"address:{digest}"


def record(user_id: str, email_type: str, outcome: str, *,
           category: str | None = None, message_id: str | None = None,
           error: str | None = None, task_id: str | None = None,
           pathway: str | None = None, template: str | None = None) -> None:
    """Write one attempt. Never raises — a failed log write must not fail a send."""
    now = datetime.now(timezone.utc)
    item: dict[str, Any] = {
        "userId": user_id,
        "sentAtTaskId": f"{now.strftime('%Y-%m-%dT%H:%M:%SZ')}#{uuid.uuid4()}",
        "emailType": email_type,
        "outcome": outcome,
        "ttl": int((now + timedelta(days=LOG_RETENTION_DAYS)).timestamp()),
    }
    for key, value in (
        ("category", category),
        ("sesMessageId", message_id),
        ("error", error[:500] if error else None),
        ("taskId", task_id),
        ("pathway", pathway),
        ("template", template),
    ):
        if value is not None:
            item[key] = value

    try:
        _table().put_item(Item=item)
    except Exception:  # noqa: BLE001 - logging must never break delivery
        logging.getLogger().exception("Failed to write email log row")


# --------------------------------------------------------------------------- send-once markers
# A marker row per (user, type) for emails that must reach a person exactly once, whoever asks.
# It shares the log table so it needs no new infrastructure; its sort key starts with ONCE_PREFIX
# instead of a timestamp, and `scripts/report_email.py` leaves those rows out of send counts.
ONCE_PREFIX = "once#"
ONCE_MARKER = "once_marker"


def claim_once(user_id: str, email_type: str) -> bool:
    """True for the first caller per (user, type), False for everyone after.

    A conditional put, so two callers at the same moment (the app and Apple's server notification
    both reporting one purchase) cannot both win. Raises on anything other than "already
    claimed": failing to claim must not be mistaken for permission to send.
    """
    now = datetime.now(timezone.utc)
    table = _table()
    try:
        table.put_item(
            Item={
                "userId": user_id,
                "sentAtTaskId": f"{ONCE_PREFIX}{email_type}",
                "emailType": email_type,
                "outcome": ONCE_MARKER,
                "claimedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "ttl": int((now + timedelta(days=LOG_RETENTION_DAYS)).timestamp()),
            },
            ConditionExpression="attribute_not_exists(userId)",
        )
        return True
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return False
