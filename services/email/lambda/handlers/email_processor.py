"""Email service Lambda — sends, schedules, and listens.

Pathways, routed in `handler` at the bottom:

1. LEGACY SEND — `{emailAddress, templateType, variables}` with no `invocationType`. What auth
   has always sent for the welcome and password-reset emails. Kept byte-compatible, so auth and
   this Lambda can be deployed in either order.
2. SEND_NOW — `{userId?, emailAddress?, emailType, variables?}`. One email, immediately.
3. SCHEDULE_FANOUT — EventBridge, every 15 minutes. Splits the shard space and self-invokes one
   worker per range. Sends nothing itself.
4. PROCESS_SHARD_RANGE — a worker: ripe tasks are claimed, sent, logged, deleted.
5. ENQUEUE_SERIES — `{userId, series}`. Queues a lifecycle series (auth fires "new_user").
5b. SEND_ONCE — `{userId, emailType}`. SEND_NOW, but at most once per user and type, guarded by a
   marker row in `email-log`. The entitlements service fires "welcome-premium" through it when a
   user's first grant is created; the app and Apple can both report that, so it may arrive twice.
6. SNS — SES bounce and complaint events, from the per-environment feedback topic. Hard
   bounces and complaints are written to `email-suppressions`; a complaint also opts the user
   out of all content email.
7. API GATEWAY, PUBLIC — the unsubscribe surface, authenticated by a signed token alone:
     POST /email/unsubscribe?t=…   RFC 8058 one-click (what Gmail/Yahoo call)
     GET  /email/preferences?t=…   current choices, for the page on liftthebull.io
     POST /email/preferences?t=…   save choices

The queue is a copy of the notifications service's (see `utils/tasks.py`); the reasoning about
shards, bins and claims lives there.

EVERY SEND PASSES THE SAME CHECKS, IN THIS ORDER (`send_email`): known type → an address →
not suppressed → (content only) not unsubscribed → precondition → render → SES. Each "no" is a
log row, never a silent drop.
"""

import json
import logging
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

sys.path.insert(0, str(Path(__file__).parent.parent))

import boto3  # noqa: E402
import sentry_sdk  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

from utils import email_log as elog  # noqa: E402
from utils import email_types, render, scheduling, stores, tasks  # noqa: E402
from utils import unsubscribe_tokens as tokens  # noqa: E402
from utils.sentry_init import init_sentry  # noqa: E402

init_sentry()

logger = logging.getLogger()
logger.setLevel(logging.INFO)

MAX_TASKS_PER_SHARD = 100
# SES allows 14/s on this account. A sweep sends sequentially and pauses this long between
# sends, which keeps a large batch near 10/s and leaves headroom for transactional mail.
SEND_INTERVAL_SECONDS = 0.1

# SES error codes worth retrying on the next sweep. Anything else is a permanent failure — a
# rejected message or a missing config set will fail identically every 15 minutes forever.
_TRANSIENT_SES_CODES = {
    "Throttling", "ThrottlingException", "TooManyRequestsException", "ServiceUnavailable",
    "InternalFailure", "RequestTimeout", "LimitExceededException",
}

_ses = None
_lambda_client = None


def _ses_client():
    global _ses
    if _ses is None:
        _ses = boto3.client("ses")
    return _ses


def _self_invoke(payload: dict) -> None:
    global _lambda_client
    if _lambda_client is None:
        _lambda_client = boto3.client("lambda")
    _lambda_client.invoke(
        FunctionName=os.environ["SELF_FUNCTION_NAME"],
        InvocationType="Event",
        Payload=json.dumps(payload).encode("utf-8"),
    )


def _is_production() -> bool:
    return os.environ.get("ENVIRONMENT") == "production"


# --------------------------------------------------------------------------- #
# The send path
# --------------------------------------------------------------------------- #
def send_email(email_type: str, *, user_id: str | None = None,
               email_address: str | None = None, variables: dict | None = None,
               task_id: str | None = None, pathway: str = "direct") -> str:
    """Run every check, then send. Returns the outcome, which decides a task's fate."""
    def log(outcome, **kw):
        elog.record(log_key, email_type, outcome, task_id=task_id, pathway=pathway, **kw)
        return outcome

    log_key = user_id or (elog.address_key(email_address) if email_address else "unknown")

    spec = email_types.get(email_type)
    if spec is None:
        logger.warning("Unknown email type %r", email_type)
        return log(elog.SKIPPED_UNKNOWN_TYPE)
    category = spec.category
    if spec.staging_only and _is_production():
        return log(elog.FAILED_PERMANENT, category=category, error="staging-only type")

    user = stores.get_user(user_id) if user_id else {}
    address = email_address or user.get("emailAddress")
    if not address:
        return log(elog.SKIPPED_NO_ADDRESS, category=category)

    # Applies to transactional mail too. SES's own account-level list would drop it anyway;
    # checking here turns that silent drop into a log row that says why.
    if stores.suppression(address):
        return log(elog.SKIPPED_SUPPRESSED, category=category)

    one_click_url = None
    footer = None
    # Links every content template may place itself. A template that uses {{UNSUBSCRIBE_URL}}
    # has its own footer, so the injected one is dropped below.
    link_values: dict[str, str] = {}
    if not spec.is_transactional:
        if not user_id:
            # The unsubscribe token names a user; content email without one could not honour it.
            return log(elog.FAILED_PERMANENT, category=category, error="content email needs userId")
        if stores.is_opted_out(stores.preferences(user_id), category):
            return log(elog.SKIPPED_UNSUBSCRIBED, category=category)
        token = tokens.sign(user_id, category)
        one_click_url = f"{os.environ['API_BASE_URL']}/email/unsubscribe?t={token}"
        preferences_url = f"{os.environ['WEBSITE_BASE_URL']}/email/preferences?t={token}"
        link_values = {"UNSUBSCRIBE_URL": preferences_url, "PREFERENCES_URL": preferences_url}
        footer = render.footer_html(
            preferences_url=preferences_url,
            unsubscribe_note=(
                f"You’re getting this because you have a Lift the Bull account and "
                f"{email_types.CATEGORIES.get(category, {}).get('name', 'these emails').lower()} "
                f"are on."
            ),
        )

    ctx = email_types.RenderContext(
        user_id=user_id,
        user=user,
        user_properties=stores.get_user_properties(user_id) if user_id else {},
        premium_lookup=(lambda: stores.is_premium(user_id)) if user_id else (lambda: False),
        first_grant_lookup=(lambda: stores.first_grant_start(user_id)) if user_id else (lambda: None),
    )
    if not spec.precondition(ctx):
        return log(elog.SKIPPED_PRECONDITION, category=category)

    # One type may have several designs (the welcome: free, $49.99 or $59.99); the log row and an
    # SES tag record which one went out, and the subject follows the design.
    template = spec.template_name(ctx)
    try:
        body = render.load_template(template)
    except ClientError as e:
        return log(elog.FAILED_PERMANENT, category=category, template=template,
                   error=f"template {template}: {e.response['Error'].get('Code')}")
    values = {**link_values, **spec.variables(ctx), **(variables or {})}
    if render.has_own_footer(body):
        footer = None
    body = render.with_footer(render.fill(body, values), footer)
    text = render.load_text_template(template)

    raw = render.build_message(
        sender=os.environ["SENDER_EMAIL"],
        recipient=address,
        subject=spec.subject_for(template),
        body_html=body,
        body_text=render.fill(text, values) if text else None,
        one_click_url=one_click_url,
    )
    # Tag values may only hold [A-Za-z0-9_-]; type keys, categories and UUIDs all qualify.
    # `userId` comes back on the bounce/complaint event, which is how a suppression row learns
    # whose address it was.
    ses_tags = [{"Name": "emailType", "Value": spec.key}, {"Name": "category", "Value": category},
                {"Name": "template", "Value": template}]
    if user_id:
        ses_tags.append({"Name": "userId", "Value": user_id})

    try:
        resp = _ses_client().send_raw_email(
            Source=os.environ["SENDER_EMAIL"],
            Destinations=[address],
            RawMessage={"Data": raw},
            ConfigurationSetName=os.environ[spec.config_set_env],
            Tags=ses_tags,
        )
    except ClientError as e:
        code = e.response["Error"].get("Code", "")
        outcome = elog.FAILED_TRANSIENT if code in _TRANSIENT_SES_CODES else elog.FAILED_PERMANENT
        logger.warning("SES %s for %s/%s: %s", code, log_key, email_type, e)
        return log(outcome, category=category, template=template, error=f"{code}: {e}")
    except Exception as e:  # noqa: BLE001 - network and the like: worth one more try
        sentry_sdk.capture_exception(e)
        return log(elog.FAILED_TRANSIENT, category=category, template=template, error=str(e))

    return log(elog.DELIVERED, category=category, template=template,
               message_id=resp.get("MessageId"))


# --------------------------------------------------------------------------- #
# Direct sends
# --------------------------------------------------------------------------- #
def legacy_send(event: Dict[str, Any]) -> Dict[str, Any]:
    """Auth's original payload. Same response shape as before."""
    email_address = event.get("emailAddress")
    template_type = event.get("templateType")
    if not email_address or not template_type:
        return {"statusCode": 500, "body": json.dumps({"error": "emailAddress and templateType are required"})}
    outcome = send_email(template_type, user_id=event.get("userId"), email_address=email_address,
                         variables=event.get("variables") or {}, pathway="direct")
    status = 200 if outcome == elog.DELIVERED else 500
    return {"statusCode": status, "body": json.dumps({"outcome": outcome})}


def send_now(event: Dict[str, Any]) -> Dict[str, Any]:
    email_type = event.get("emailType") or event.get("templateType")
    if not email_type or not (event.get("userId") or event.get("emailAddress")):
        return {"error": "SEND_NOW needs emailType and userId or emailAddress"}
    outcome = send_email(email_type, user_id=event.get("userId"),
                         email_address=event.get("emailAddress"),
                         variables=event.get("variables") or {}, pathway="direct")
    return {"status": "ok", "outcome": outcome}


def send_once(event: Dict[str, Any]) -> Dict[str, Any]:
    """Send `emailType` to `userId` unless it has been sent (or claimed) for them before.

    The marker is claimed BEFORE sending, so a second caller arriving mid-send is turned away. A
    transient SES failure does not give the marker back — that would let a later trigger send a
    duplicate — it queues the email for the next sweep instead, which retries transients itself.
    """
    email_type, user_id = event.get("emailType"), event.get("userId")
    if not email_type or not user_id:
        return {"error": "SEND_ONCE needs emailType and userId"}
    if email_types.get(email_type) is None:
        return {"error": f"Unknown email type {email_type!r}"}
    if not elog.claim_once(user_id, email_type):
        logger.info("SEND_ONCE %s for %s: already claimed", email_type, user_id)
        return {"status": "ok", "outcome": "already_sent"}
    outcome = send_email(email_type, user_id=user_id, variables=event.get("variables") or {},
                         pathway="once")
    if outcome == elog.FAILED_TRANSIENT:
        scheduling.enqueue(user_id, email_type, datetime.now(timezone.utc), dedupe=True)
        logger.info("SEND_ONCE %s for %s: transient failure, queued for the next sweep",
                    email_type, user_id)
    return {"status": "ok", "outcome": outcome}


# --------------------------------------------------------------------------- #
# The queue
# --------------------------------------------------------------------------- #
def schedule_fanout(event: Dict[str, Any]) -> Dict[str, Any]:
    ranges = tasks.shard_ranges(int(event.get("concurrency") or 1))
    for start, end in ranges:
        _self_invoke({"invocationType": "PROCESS_SHARD_RANGE", "shardStart": start, "shardEnd": end})
    logger.info("Fanned out %d worker(s) over %d shards", len(ranges), tasks.SHARD_COUNT)
    return {"status": "ok", "workers": len(ranges)}


def process_shard_range(event: Dict[str, Any]) -> Dict[str, Any]:
    start, end = int(event["shardStart"]), int(event["shardEnd"])
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    claimed_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    counts = {"claimed": 0, "delivered": 0, "skipped": 0, "failed": 0}

    for shard in range(start, end + 1):
        for task in tasks.ripe_tasks(shard, now, limit=MAX_TASKS_PER_SHARD):
            if not tasks.claim_task(shard, task["dueAtTaskId"], now):
                continue
            counts["claimed"] += 1
            # One bad task must not stop the range. On an unexpected error the claim is left in
            # place, so stale-recovery retries it in 30 minutes rather than every sweep.
            try:
                outcome = send_email(
                    task["emailType"], user_id=task["userId"],
                    variables=dict(task.get("variables") or {}),
                    task_id=task.get("taskId"), pathway="scheduled",
                )
            except Exception:  # noqa: BLE001
                logger.exception("Email task %s failed unexpectedly", task.get("taskId"))
                counts["failed"] += 1
                continue

            if outcome == elog.FAILED_TRANSIENT:
                tasks.release_task(shard, task["dueAtTaskId"])
                counts["failed"] += 1
            else:
                tasks.delete_task(shard, task["dueAtTaskId"], claimed_at)
                if outcome == elog.DELIVERED:
                    counts["delivered"] += 1
                elif outcome == elog.FAILED_PERMANENT:
                    counts["failed"] += 1
                else:
                    counts["skipped"] += 1
            if outcome == elog.DELIVERED:
                time.sleep(SEND_INTERVAL_SECONDS)

    logger.info("Shards %d-%d: %s", start, end, counts)
    return {"status": "ok", **counts}


def enqueue_series(event: Dict[str, Any]) -> Dict[str, Any]:
    user_id, series = event.get("userId"), event.get("series")
    if not user_id or not series:
        return {"error": "ENQUEUE_SERIES needs userId and series"}
    queued = scheduling.enqueue_series(user_id, series)
    logger.info("Series %s for %s: queued %s", series, user_id, queued or "nothing")
    return {"status": "ok", "queued": queued}


# --------------------------------------------------------------------------- #
# SES feedback (SNS)
# --------------------------------------------------------------------------- #
def _tag(mail: dict, name: str) -> str | None:
    values = (mail.get("tags") or {}).get(name) or []
    return values[0] if values else None


def handle_ses_event(message: dict) -> str:
    """One SES event. Config-set events carry `eventType`; identity notifications carry
    `notificationType` — both are accepted so a misrouted topic still works."""
    kind = message.get("eventType") or message.get("notificationType")
    mail = message.get("mail") or {}
    message_id = mail.get("messageId")
    user_id = _tag(mail, "userId")

    if kind == "Bounce":
        bounce = message.get("bounce") or {}
        if bounce.get("bounceType") != "Permanent":
            # Transient (mailbox full, out-of-office…). SES retries those itself; suppressing
            # would wrongly cut off someone whose inbox was briefly unhappy.
            logger.info("Transient bounce on %s (%s)", message_id, bounce.get("bounceSubType"))
            return "ignored_transient_bounce"
        for r in bounce.get("bouncedRecipients") or []:
            if r.get("emailAddress"):
                stores.suppress(r["emailAddress"], "bounce", sub_type=bounce.get("bounceSubType"),
                                message_id=message_id, user_id=user_id)
        return "suppressed_bounce"

    if kind == "Complaint":
        complaint = message.get("complaint") or {}
        for r in complaint.get("complainedRecipients") or []:
            if r.get("emailAddress"):
                stores.suppress(r["emailAddress"], "complaint",
                                sub_type=complaint.get("complaintFeedbackType"),
                                message_id=message_id, user_id=user_id)
        # A spam report means "stop", whatever the category. Opting out as well as suppressing
        # keeps the user's preferences truthful if the suppression is ever lifted.
        if user_id:
            stores.opt_out(user_id, email_types.ALL, source="complaint")
        return "suppressed_complaint"

    logger.info("Ignoring SES event %r", kind)
    return "ignored"


def handle_sns(event: Dict[str, Any]) -> Dict[str, Any]:
    results = []
    for record in event.get("Records") or []:
        try:
            message = json.loads(record["Sns"]["Message"])
            results.append(handle_ses_event(message))
        except Exception as e:  # noqa: BLE001 - raising would make SNS retry the whole batch
            sentry_sdk.capture_exception(e)
            logger.exception("Failed to handle SES event")
            results.append("error")
    return {"status": "ok", "results": results}


# --------------------------------------------------------------------------- #
# Public API — unsubscribe and preferences
# --------------------------------------------------------------------------- #
def _api_response(status: int, body: dict) -> Dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            # Same as the website's support and android-interest handlers. The token is the
            # credential, not the origin, so there is nothing to gain by narrowing this.
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(body),
    }


def _preferences_body(user_id: str, highlighted: str) -> dict:
    prefs = stores.preferences(user_id)
    return {
        "categories": [
            {"key": key, "name": meta["name"], "description": meta["description"],
             "subscribed": key not in prefs["optedOut"]}
            for key, meta in email_types.CATEGORIES.items()
        ],
        "optedOutAll": prefs["optedOutAll"],
        # The category of the email the link came from, so the page can point at it.
        "highlighted": highlighted if highlighted in email_types.CATEGORIES else None,
    }


def handle_api(event: Dict[str, Any]) -> Dict[str, Any]:
    method = event.get("httpMethod")
    path = event.get("path") or ""
    params = event.get("queryStringParameters") or {}
    verified = tokens.verify(params.get("t"))
    if verified is None:
        return _api_response(400, {"error": "This link is invalid or incomplete."})
    user_id, token_category = verified

    if method == "POST" and path.endswith("/email/unsubscribe"):
        # RFC 8058: the body is `List-Unsubscribe=One-Click`, but the token in the URL is what
        # matters — mail providers send exactly what the header gave them.
        stores.opt_out(user_id, token_category, source="one-click")
        logger.info("One-click unsubscribe: %s from %s", user_id, token_category)
        return _api_response(200, {"message": "Unsubscribed."})

    if path.endswith("/email/preferences"):
        if method == "GET":
            # Reads only. Link scanners prefetch every URL in an email; a GET that changed
            # anything would unsubscribe people who never clicked.
            return _api_response(200, _preferences_body(user_id, token_category))
        if method == "POST":
            try:
                body = json.loads(event.get("body") or "{}")
            except ValueError:
                return _api_response(400, {"error": "Malformed request."})
            if event.get("isBase64Encoded"):
                return _api_response(400, {"error": "Malformed request."})
            opted_out = [c for c in (body.get("optedOut") or []) if c in email_types.CATEGORIES]
            stores.set_preferences(user_id, opted_out, body.get("all") is True, source="preferences-page")
            logger.info("Preferences saved for %s: out=%s all=%s", user_id, opted_out, body.get("all") is True)
            return _api_response(200, _preferences_body(user_id, token_category))

    return _api_response(404, {"error": "Not found"})


# --------------------------------------------------------------------------- #
def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    try:
        invocation_type = event.get("invocationType")
        if invocation_type == "SCHEDULE_FANOUT":
            return schedule_fanout(event)
        if invocation_type == "PROCESS_SHARD_RANGE":
            return process_shard_range(event)
        if invocation_type == "SEND_NOW":
            return send_now(event)
        if invocation_type == "SEND_ONCE":
            return send_once(event)
        if invocation_type == "ENQUEUE_SERIES":
            return enqueue_series(event)

        records = event.get("Records") or []
        if records and records[0].get("EventSource") == "aws:sns":
            return handle_sns(event)

        if event.get("httpMethod"):
            return handle_api(event)

        if invocation_type is None and event.get("templateType"):
            return legacy_send(event)

        logger.warning("Unrecognised event: %s", json.dumps(event)[:500])
        return {"error": "Unrecognised event"}
    except Exception as e:
        sentry_sdk.capture_exception(e)
        logger.error("Email handler failed: %s\n%s", e, traceback.format_exc())
        if event.get("httpMethod"):
            return _api_response(500, {"error": "Something went wrong. Please try again."})
        # Returned, not raised, as the original handler did: an async invoke that raises is
        # retried by Lambda, and a retry after a send that did go out is a duplicate email.
        return {"statusCode": 500, "body": json.dumps({"error": str(e)})}
