"""The state the sender consults: who a user is, who cannot be mailed, and what they opted out of.

THREE TABLES, THREE OWNERS.
  * `users` / `user-properties` / `entitlement-grants` belong to other services. Read-only here, and
    referenced by CONSTRUCTED NAME rather than a CDK ref: the email stack is created before both
    (auth invokes email), so a real reference would be a dependency cycle. Same workaround the
    insights ARN already uses in `app.py`.
  * `email-suppressions` — addresses SES told us are undeliverable (hard bounce) or that marked
    us as spam (complaint). Keyed by lower-cased ADDRESS, because that is what SES reports and
    what is actually undeliverable; `userId` rides along when known.
  * `email-preferences` — category opt-outs. Keyed by USER, because the unsubscribe token
    names a user. Kept out of user-properties so the app's key-presence sync can never write it.
"""

import os
from datetime import datetime, timezone
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key

_dynamodb = None


def _resource():
    global _dynamodb
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb")
    return _dynamodb


def _table(env_var: str):
    name = os.environ.get(env_var)
    if not name:
        raise ValueError(f"{env_var} environment variable not set")
    return _resource().Table(name)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalise(email_address: str) -> str:
    return email_address.strip().lower()


# --------------------------------------------------------------------------- users
def get_user(user_id: str) -> dict[str, Any]:
    """The user's auth row, or {}. Only the address, name and creation time are ever used."""
    resp = _table("USERS_TABLE_NAME").get_item(
        Key={"userId": user_id},
        ProjectionExpression="userId, emailAddress, fullName, createdDatetime",
    )
    return resp.get("Item") or {}


def get_user_properties(user_id: str) -> dict[str, Any]:
    resp = _table("USER_PROPERTIES_TABLE_NAME").get_item(Key={"userId": user_id})
    return resp.get("Item") or {}


def first_grant_start(user_id: str) -> str | None:
    """`startUtc` of the user's earliest entitlement grant, or None if they have none. The
    grants table sorts by `startUtc` under `userId`, so this is one key-ordered read."""
    resp = _table("ENTITLEMENT_GRANTS_TABLE_NAME").query(
        KeyConditionExpression=Key("userId").eq(user_id),
        ScanIndexForward=True,
        Limit=1,
        ProjectionExpression="startUtc",
    )
    items = resp.get("Items", [])
    return str(items[0]["startUtc"]) if items else None


def is_premium(user_id: str) -> bool:
    """Any entitlement grant still running. The same query the sessions and insights services
    gate on (`utils/entitlement_check.py` there), so "premium" means one thing across the
    backend. Sandbox grants count, which is right on staging, where sandbox purchases are the
    real ones."""
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
    resp = _table("ENTITLEMENT_GRANTS_TABLE_NAME").query(
        IndexName="userId-endUtc-index",
        KeyConditionExpression=Key("userId").eq(user_id) & Key("endUtc").gt(now_utc),
        Limit=1,
    )
    return len(resp.get("Items", [])) > 0


# --------------------------------------------------------------------------- suppressions
def suppression(email_address: str) -> dict[str, Any] | None:
    resp = _table("EMAIL_SUPPRESSIONS_TABLE_NAME").get_item(
        Key={"emailAddress": normalise(email_address)}
    )
    return resp.get("Item")


def suppress(email_address: str, reason: str, *, sub_type: str | None = None,
             message_id: str | None = None, user_id: str | None = None,
             source: str = "ses-feedback") -> None:
    """Record an address as undeliverable. Idempotent — a second bounce just refreshes the row,
    keeping `firstAt` so the original event is not lost.

    EVERY ATTRIBUTE NAME IS ALIASED, not just the ones known to be reserved. `subType` turned out
    to be a DynamoDB reserved word, and the first live hard bounce (2026-12-16) failed on it and
    was never recorded. Aliasing all of them means a field added here later cannot repeat that.
    """
    fields: dict[str, Any] = {"reason": reason, "lastAt": _now(), "source": source,
                              "subType": sub_type, "sesMessageId": message_id, "userId": user_id}
    fields = {k: v for k, v in fields.items() if v}
    names = {f"#{k}": k for k in [*fields, "firstAt"]}
    values: dict[str, Any] = {f":{k}": v for k, v in fields.items()}
    sets = [f"#{k} = :{k}" for k in fields]
    sets.append("#firstAt = if_not_exists(#firstAt, :lastAt)")
    _table("EMAIL_SUPPRESSIONS_TABLE_NAME").update_item(
        Key={"emailAddress": normalise(email_address)},
        UpdateExpression="SET " + ", ".join(sets),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


# --------------------------------------------------------------------------- preferences
def preferences(user_id: str) -> dict[str, Any]:
    """`{optedOut: {category: at}, optedOutAll: bool}` — empty means subscribed to everything."""
    resp = _table("EMAIL_PREFERENCES_TABLE_NAME").get_item(Key={"userId": user_id})
    item = resp.get("Item") or {}
    return {
        "optedOut": dict(item.get("optedOut") or {}),
        "optedOutAll": item.get("optedOutAll") is True,
    }


def is_opted_out(prefs: dict[str, Any], category: str) -> bool:
    return prefs.get("optedOutAll") is True or category in (prefs.get("optedOut") or {})


def set_preferences(user_id: str, opted_out: list[str], opted_out_all: bool,
                    source: str) -> None:
    """Replace the user's choices wholesale. Keeps each category's ORIGINAL opt-out time, so
    re-saving the page does not rewrite when someone first left a list."""
    existing = preferences(user_id)["optedOut"]
    now = _now()
    merged = {c: existing.get(c, now) for c in opted_out}
    _table("EMAIL_PREFERENCES_TABLE_NAME").put_item(Item={
        "userId": user_id,
        "optedOut": merged,
        "optedOutAll": bool(opted_out_all),
        "updatedAt": now,
        "updatedVia": source,
    })


def opt_out(user_id: str, category: str, source: str) -> None:
    """Add one opt-out (or all) without disturbing the others. Used by one-click and complaints."""
    if category == "all":
        _table("EMAIL_PREFERENCES_TABLE_NAME").update_item(
            Key={"userId": user_id},
            UpdateExpression="SET optedOutAll = :t, updatedAt = :now, updatedVia = :src",
            ExpressionAttributeValues={":t": True, ":now": _now(), ":src": source},
        )
        return
    prefs = preferences(user_id)
    opted = list(prefs["optedOut"])
    if category not in opted:
        opted.append(category)
    set_preferences(user_id, opted, prefs["optedOutAll"], source)
