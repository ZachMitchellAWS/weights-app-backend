"""Putting emails on the queue.

Two producers write here:
  * THE SYSTEM — `ENQUEUE_SERIES` from auth at sign-up, through `enqueue_series`.
  * A PERSON — `scripts/schedule_emails.py`, which writes task rows directly with the same
    `tasks.build_task` shape.

DEDUPE BY DEFAULT. A user never holds two pending tasks of one type: a retried sign-up, or a
script run twice, must not double-send. Checked through the `userId-index` GSI, which is
eventually consistent — fine for this, since the duplicates it guards against arrive seconds
or days apart, not microseconds.
"""

from datetime import datetime, timezone
from typing import Any

from boto3.dynamodb.conditions import Key

from utils import email_types, tasks


def pending_types(user_id: str) -> set[str]:
    resp = tasks._table().query(
        IndexName="userId-index",
        KeyConditionExpression=Key("userId").eq(user_id),
        ProjectionExpression="emailType",
    )
    return {item.get("emailType") for item in resp.get("Items", [])}


def enqueue(user_id: str, email_type: str, due_at: datetime, *,
            variables: dict[str, str] | None = None, dedupe: bool = True,
            pending: set[str] | None = None) -> dict[str, Any] | None:
    """Queue one email. Returns the task, or None if it was a duplicate."""
    if email_types.get(email_type) is None:
        raise ValueError(f"Unknown email type: {email_type}")
    if dedupe:
        if pending is None:
            pending = pending_types(user_id)
        if email_type in pending:
            return None
    item = tasks.build_task(user_id, email_type, due_at, variables=variables)
    tasks.put_task(item)
    if pending is not None:
        pending.add(email_type)
    return item


def enqueue_series(user_id: str, series: str, anchor: datetime | None = None) -> list[str]:
    """Queue every email in a lifecycle series, offset from `anchor` (default: now)."""
    steps = email_types.SERIES.get(series)
    if steps is None:
        raise ValueError(f"Unknown series: {series}")
    anchor = anchor or datetime.now(timezone.utc)
    pending = pending_types(user_id) if steps else set()
    queued = []
    for email_type, offset in steps:
        if enqueue(user_id, email_type, anchor + offset, pending=pending) is not None:
            queued.append(email_type)
    return queued
