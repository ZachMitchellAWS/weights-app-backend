"""Session generation handler.

POST /sessions/generate — premium-gated, synchronous.

The client sends only what the backend cannot know: the set plan catalog (which lives in
client code and includes plans the user created) and their free-text context. Everything
else is assembled from DynamoDB by `payload_builder`.
"""

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict

from utils import moderation, session_record
from utils.entitlement_check import check_premium
from utils.openai_client import (
    ALL_LIFTS_SCHEMA, DEFAULT_DEADLINE_SECONDS, SESSION_SCHEMA, GenerationTimeout, generate_session,
)
from utils import all_lifts_payload, payload_builder
from utils.all_lifts_payload import build_all_lifts_payload
from utils.payload_builder import build_payload
from utils.response import create_response
from utils.sentry_init import init_sentry, set_sentry_user

logger = logging.getLogger()
logger.setLevel(logging.INFO)

init_sentry()

_CONTEXT_DIR = Path(__file__).parent.parent / "context"
_PROMPT_PATH = _CONTEXT_DIR / "session_generation.md"
_ALL_LIFTS_PROMPT_PATH = _CONTEXT_DIR / "session_generation_all_lifts.md"
_prompts: dict[str, str] = {}

# Session modes. `tier` is the original feature — the five strength-tier lifts — and is what a
# request with no `mode` gets, so every client shipped before modes existed is unaffected.
# `all` builds from the user's own recently trained lifts; see `utils/all_lifts_payload.py`.
MODE_TIER = "tier"
MODE_ALL = "all"
MODES = (MODE_TIER, MODE_ALL)


def _load_system_prompt(mode: str = MODE_TIER) -> str:
    """Read each mode's prompt once per warm container."""
    if mode not in _prompts:
        path = _ALL_LIFTS_PROMPT_PATH if mode == MODE_ALL else _PROMPT_PATH
        _prompts[mode] = path.read_text(encoding="utf-8")
    return _prompts[mode]


def _parse_mode(body: dict) -> str | None:
    """The requested mode, `tier` when absent, None when unrecognised (a 400)."""
    raw = body.get("mode")
    if raw is None or raw == "":
        return MODE_TIER
    if isinstance(raw, str) and raw.strip().lower() in MODES:
        return raw.strip().lower()
    return None


# The app persists "redline" and "pr" in a set plan's effortSequence; the payload speaks the
# words the product says out loud. Accepted on input either way so a client sending its stored
# spellings does not put a word the prompt never defined in front of the model.
_EFFORT_ALIASES = {"redline": "near_max", "pr": "progress"}

# Bounds on what the user may hand the generator. The client enforces both and shows the
# user where they stand; these are the backstop, because a client is not a validator.
#
# Over-length notes are TRUNCATED, not rejected. Someone who types 520 characters meant all
# of it, and failing their request over 20 characters helps nobody — the first 500 carry the
# intent.
NOTE_CHAR_LIMIT = 500
MAX_CHIPS = 8
# At most four of the five may be switched off. Stated as a bound rather than enforced with a
# branch: the client's selector refuses to deselect the last lift, so anything past four is a
# hand-rolled request, and a session with no lifts to choose from has no honest answer.
MAX_EXCLUDED_LIFTS = 4


def _validate_request(body: dict) -> tuple[list[dict], dict] | None:
    """Pull the catalog and context out of the request body, or None if unusable."""
    catalog = body.get("set_plan_catalog")
    if not isinstance(catalog, list) or not catalog:
        return None

    cleaned = []
    for plan in catalog:
        if not isinstance(plan, dict):
            return None
        if not plan.get("id") or not plan.get("name") or not isinstance(plan.get("sequence"), list):
            return None
        sequence = [
            _EFFORT_ALIASES.get(str(e).lower(), str(e).lower())
            for e in plan["sequence"]
        ]
        # `ref` is what the model actually returns — see SESSION_SCHEMA. Two or three
        # characters it can copy without counting, in place of a 36-character UUID it
        # provably cannot. Assigned by position, so it is stable within a request and
        # meaningless outside one.
        cleaned.append({
            "id": plan["id"],
            "ref": f"p{len(cleaned) + 1}",
            "name": plan["name"],
            "sequence": sequence,
            "description": plan.get("description", ""),
        })

    raw_context = body.get("user_context") or {}
    chips = [c for c in (raw_context.get("chips") or []) if isinstance(c, str)]
    note = raw_context.get("note") or ""
    if not isinstance(note, str):
        note = ""

    context = {
        "chips": chips[:MAX_CHIPS],
        "note": note[:NOTE_CHAR_LIMIT],
        "excluded_lifts": _clean_excluded_lifts(raw_context.get("excluded_lifts")),
    }
    return cleaned, context


def _clean_excluded_lifts(raw) -> list[str]:
    """Lifts the user switched off, resolved to canonical names.

    Absent, malformed or unrecognised input all resolve to "nothing excluded" rather than a
    400. This field NARROWS a session; a request that fails to narrow it is still a perfectly
    answerable request, and rejecting one would turn a cosmetic client bug into a dead Session
    tab.

    Matched case-insensitively and mapped back to the canonical spelling, because the payload
    keys `strength.lifts` by exact name and a near-miss would silently exclude nothing.
    """
    if not isinstance(raw, list):
        return []

    canonical = {name.lower(): name for name in payload_builder.CORE_EXERCISES}
    names: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        match = canonical.get(item.strip().lower())
        if match and match not in names:
            names.append(match)

    # Never leave the generator with nothing to pick from. The whole list is dropped rather
    # than trimmed to four: which four to keep would be our choice, not the user's, and
    # training a lift they explicitly switched off is worse than ignoring a request the UI
    # cannot produce in the first place.
    if len(names) > MAX_EXCLUDED_LIFTS:
        logger.warning(
            "Ignoring excluded_lifts: %d of %d excluded leaves nothing to choose from",
            len(names), len(payload_builder.CORE_EXERCISES),
        )
        return []

    return names


def _resolve_response(session: dict, lifts: dict, catalog: list[dict]) -> bool:
    """Turn the model's names and refs into real ids, IN PLACE. False if anything is unknown.

    Replaces an older `_validate_response` that checked ids the model echoed back. That was
    the wrong division of labour: transcribing a 36-character low-entropy UUID is a
    token-level task models fail at, and production proved it — a returned
    `00000000-0000-0000-000000000121` against a real `00000000-0000-0000-0000-000000000121`,
    one group short. Now the model never handles an id at all; it names a lift and quotes a
    two-character plan ref, and the ids are filled in here from the same tables they were
    sent from. An id can no longer be wrong, because the model never touches one.

    Rewrites each item to the shape the CLIENT already expects — `exercise_id`,
    `exercise_name`, `set_plan_id`, `set_plan_name`, `rationale` — so the response contract
    and the iOS decoder are unchanged by this.

    Still returns False rather than dropping bad items. A session missing a lift silently is
    worse than a retryable failure, and the prompt's own rules make an unresolvable name a
    sign that something is wrong rather than an ordinary miss.

    An EMPTY items list is valid and is not checked here. The prompt tells the model never
    to prescribe work already done today, so a user who has trained all five lifts gets a
    correct answer of "nothing" — see `generate`, which reports it as its own outcome.
    """
    items = session.get("items")
    if not isinstance(items, list):
        return False

    # Case- and whitespace-insensitive: the model is quoting these back as prose, and a
    # capitalisation difference is not a reason to fail a whole session.
    # Keyed by the canonical name, VALUE carries it too: `strength.lifts` entries hold only
    # id/tier/readiness, so the name lives in the dict key and would otherwise be lost here.
    lift_by_name = {name.strip().lower(): (name, lift) for name, lift in lifts.items()}
    plan_by_ref = {p["ref"].strip().lower(): p for p in catalog}
    # Fallback only. Ambiguous when the user has written a plan sharing a built-in's name,
    # so it is used solely when the ref itself does not resolve.
    plan_by_name: dict[str, dict] = {}
    for p in catalog:
        plan_by_name.setdefault(p["name"].strip().lower(), p)

    resolved = []
    for item in items:
        match = lift_by_name.get(str(item.get("exercise_name", "")).strip().lower())
        if match is None:
            logger.warning("Model returned unknown exercise_name: %r", item.get("exercise_name"))
            return False
        lift_name, lift = match

        plan = plan_by_ref.get(str(item.get("set_plan_ref", "")).strip().lower())
        if plan is None:
            plan = plan_by_name.get(str(item.get("set_plan_name", "")).strip().lower())
            if plan is not None:
                logger.warning("set_plan_ref %r unknown; recovered by name %r",
                               item.get("set_plan_ref"), item.get("set_plan_name"))
        if plan is None:
            logger.warning("Model returned unknown set_plan_ref: %r (name %r)",
                           item.get("set_plan_ref"), item.get("set_plan_name"))
            return False

        resolved.append({
            "exercise_id": lift["id"],
            "exercise_name": lift_name,
            "set_plan_id": plan["id"],
            # The catalog's spelling, not the model's. If it paraphrased the plan name while
            # quoting the right ref, the client should still show what it actually got.
            "set_plan_name": plan["name"],
            "rationale": str(item.get("rationale", "")),
        })

    session["items"] = resolved
    return True


def _resolve_all_response(session: dict, lifts: list[dict], catalog: list[dict]) -> bool:
    """All Lifts counterpart of `_resolve_response`: refs to real ids, IN PLACE.

    The model quotes an `exercise_ref` ("l3") for the lift. A ref that does not resolve falls
    back to `exercise_name`, but only when exactly one offered lift has that name — custom
    names can collide, and guessing between two would put the wrong lift in the session.

    Same contract as Tier Lifts: rewritten to the shape the client already decodes, and False
    on anything unknown rather than silently dropping the item.
    """
    items = session.get("items")
    if not isinstance(items, list):
        return False

    lift_by_ref = {lf["ref"].strip().lower(): lf for lf in lifts}
    names: dict[str, list[dict]] = {}
    for lf in lifts:
        names.setdefault(" ".join(lf["name"].split()).lower(), []).append(lf)
    plan_by_ref = {p["ref"].strip().lower(): p for p in catalog}
    plan_by_name: dict[str, dict] = {}
    for p in catalog:
        plan_by_name.setdefault(p["name"].strip().lower(), p)

    resolved, seen = [], set()
    for item in items:
        lift = lift_by_ref.get(str(item.get("exercise_ref", "")).strip().lower())
        if lift is None:
            same_name = names.get(" ".join(str(item.get("exercise_name", "")).split()).lower(), [])
            if len(same_name) == 1:
                lift = same_name[0]
                logger.warning("exercise_ref %r unknown; recovered by name %r",
                               item.get("exercise_ref"), item.get("exercise_name"))
        if lift is None:
            logger.warning("Model returned unknown exercise_ref: %r (name %r)",
                           item.get("exercise_ref"), item.get("exercise_name"))
            return False
        if lift["ref"] in seen:
            logger.warning("Model returned %s twice", lift["ref"])
            return False
        seen.add(lift["ref"])

        plan = plan_by_ref.get(str(item.get("set_plan_ref", "")).strip().lower())
        if plan is None:
            plan = plan_by_name.get(str(item.get("set_plan_name", "")).strip().lower())
            if plan is not None:
                logger.warning("set_plan_ref %r unknown; recovered by name %r",
                               item.get("set_plan_ref"), item.get("set_plan_name"))
        if plan is None:
            logger.warning("Model returned unknown set_plan_ref: %r (name %r)",
                           item.get("set_plan_ref"), item.get("set_plan_name"))
            return False

        resolved.append({
            "exercise_id": lift["id"],
            "exercise_name": lift["name"],
            "set_plan_id": plan["id"],
            "set_plan_name": plan["name"],
            "rationale": str(item.get("rationale", "")),
        })

    session["items"] = resolved
    return True


# Session size bounds from the prompt's rules 8 and 9. Duplicated here ON PURPOSE: the
# prompt is the instruction and this is the measurement, and the whole reason this exists is
# that the two can disagree.
MAX_ITEMS = 3
MAX_TOTAL_SETS = 12
# Counted across the WHOLE session, not per lift: two lifts on a plan with one `progress`
# entry each and one lift on a plan holding two are the same spend. One, because the session
# spends its attempt on the priority lift and nowhere else — a plan carrying two `progress`
# entries (Wave Loading) trips this too, which is the intent.
MAX_PROGRESS_SETS = 1

# All Lifts: a session drawn from a whole collection is naturally a main lift plus
# accessories, so it is allowed to be wider. Same single progress set.
ALL_LIFTS_MAX_ITEMS = 5
ALL_LIFTS_MAX_TOTAL_SETS = 15


def _log_size_compliance(session: dict, catalog: list[dict], mode: str = MODE_TIER) -> None:
    """Record whether the model respected the session-size rules. Never rejects.

    These are soft rules with legitimate escape hatches — `Extra time today` licenses a
    bigger session, and a user who asks for one should get one — so a hard cap here would
    override the user to satisfy a default. Trimming is worse still: dropping an item leaves
    the `summary` describing lifts that are no longer in the session.

    So this only counts and logs. It exists because "the model is ignoring the budget" was
    caught by a user noticing 15-set sessions, which is a slow and unreliable way to learn
    it. Filter CloudWatch on `session_size` to see the compliance rate directly, and note
    that some breaches are correct — cross-reference the chips before concluding anything.
    """
    by_id = {p["id"]: (p.get("sequence") or []) for p in catalog}
    items = session.get("items") or []
    sequences = [by_id.get(i.get("set_plan_id"), []) for i in items]

    total_sets = sum(len(seq) for seq in sequences)
    progress_sets = sum(seq.count("progress") for seq in sequences)

    max_items, max_sets = ((ALL_LIFTS_MAX_ITEMS, ALL_LIFTS_MAX_TOTAL_SETS) if mode == MODE_ALL
                           else (MAX_ITEMS, MAX_TOTAL_SETS))
    over = (len(items) > max_items
            or total_sets > max_sets
            or progress_sets > MAX_PROGRESS_SETS)
    logger.log(
        logging.WARNING if over else logging.INFO,
        "session_size mode=%s lifts=%d sets=%d progress=%d over_budget=%s plans=%s",
        mode, len(items), total_sets, progress_sets, over,
        [i.get("set_plan_name") or i.get("set_plan_id") for i in items],
    )


def _is_staging() -> bool:
    return os.environ.get("ENVIRONMENT") == "staging"


def _premium_ok(user_id: str) -> bool:
    """Premium gate, waived in staging.

    Staging has no App Store sandbox subscriptions behind most test accounts, and the
    client's `PremiumOverride` only flips its own local state — the backend would still
    return 402 and the feature would be untestable end to end without buying something.

    Fails CLOSED in production: this reads the environment the stack itself injected, so
    a missing or unexpected value gates rather than opens.
    """
    if _is_staging():
        if not check_premium(user_id):
            logger.info("Staging: premium gate waived for user %s", user_id)
        return True
    return check_premium(user_id)


# Time reserved AFTER the model call returns: validating ids, building the response, writing
# the record, and letting Sentry flush. Small, but it is the difference between a structured
# 503 the client can retry and the Lambda being killed mid-sentence.
#
# 3.0, down from 5.0 on 2026-09-22 after measuring what the tail actually costs. Across 38
# production invocations the work after generation returns — building the response, writing
# the session record, returning — took a MEDIAN OF 0.05s and a MAX OF 0.16s. Five seconds was
# roughly thirty times the worst observed case, and every one of those seconds came straight
# out of the model's budget.
#
# The floor is not zero. `session_record.MIN_REMAINING_MS` is 2000: below two seconds the
# record write skips itself rather than risk being killed mid-write. So 3.0 keeps a full
# second of margin above that, which is ~6x the worst tail ever seen. Do not go below 2.5.
#
# Moderation does NOT need its own allowance here: it runs before `_deadline_from` is called,
# so the time it spends is already gone from `get_remaining_time_in_millis()` and generation's
# budget shrinks to match automatically.
RESPONSE_RESERVE_SECONDS = 3.0


def _deadline_from(context: Any) -> float:
    """How long the model call may run, from the Lambda's own remaining time.

    Derived rather than hardcoded because everything before this point — cold start, SSM
    fetch, four DynamoDB queries — spends from the same budget. A fixed constant cannot see
    any of that, which is how a "20 second" cap ended up overrunning a 28 second function.
    """
    try:
        remaining = context.get_remaining_time_in_millis() / 1000.0
    except Exception:
        return DEFAULT_DEADLINE_SECONDS
    return remaining - RESPONSE_RESERVE_SECONDS


def _finalise(context, user_id, chips, note, note_used, mod_status, mod_categories,
              outcome, elapsed, session, excluded_lifts=None,
              attempts=1, retry_reason=None, mode=MODE_TIER) -> None:
    """Record the request and, if warranted, count it against the user.

    One function so that no exit path can quietly skip it — an `outcome` field is worthless
    if only the success path ever writes one. Both calls swallow their own failures, so this
    can never cost the caller its response.
    """
    session_record.record(
        context,
        user_id=user_id,
        chips=chips,
        excluded_lifts=excluded_lifts or [],
        attempts=attempts,
        retry_reason=retry_reason,
        note=note,
        note_used=note_used,
        moderation_status=mod_status,
        moderation_categories=mod_categories,
        outcome=outcome,
        duration_ms=int(elapsed * 1000),
        # Same default as `openai_client.generate_session`, so the record names the model
        # that actually ran even if the env var is ever missing.
        model=os.environ.get("OPENAI_MODEL", "gpt-5.6-terra"),
        session=session,
        mode=mode,
    )
    if moderation.counts_as_violation(mod_status):
        session_record.increment_violation(context, user_id)


def generate(event: Dict[str, Any], user_id: str, context: Any) -> Dict[str, Any]:
    if not _premium_ok(user_id):
        return create_response(402, {
            "error": "Premium required",
            "message": "Session generation requires an active subscription",
        })

    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return create_response(400, {"error": "Invalid JSON", "message": "Request body is not valid JSON"})

    mode = _parse_mode(body)
    if mode is None:
        return create_response(400, {
            "error": "Invalid request",
            "message": f"mode must be one of: {', '.join(MODES)}",
        })

    parsed = _validate_request(body)
    if parsed is None:
        return create_response(400, {
            "error": "Invalid request",
            "message": "set_plan_catalog must be a non-empty list of {id, name, sequence}",
        })
    catalog, user_context = parsed
    if mode == MODE_ALL:
        # The lift selector is the five tier lifts; it has nothing to say about a collection.
        user_context = dict(user_context, excluded_lifts=[])

    # Screened BEFORE the payload is built, so flagged text never enters it at all.
    #
    # Placed here rather than later for a second reason: `_deadline_from` reads the Lambda's
    # REMAINING time, so whatever moderation spends is already subtracted from generation's
    # budget by the time that is computed. No manual arithmetic, no double-spending.
    note_allowed, mod_categories, mod_status = moderation.screen(user_context["note"])
    raw_note = user_context["note"]
    if not note_allowed:
        # Blanked, not annotated. Telling the model something was removed only invites it to
        # speculate about what.
        user_context = dict(user_context, note="")

    try:
        if mode == MODE_ALL:
            payload = build_all_lifts_payload(user_id, catalog, user_context)
        else:
            payload = build_payload(user_id, catalog, user_context)
    except Exception as e:
        logger.exception("Failed to assemble payload")
        # Deliberately not `str(e)`. The exception can carry fragments of the request,
        # including the user's note, and this string goes to the client.
        return create_response(500, {
            "error": "Payload error",
            "message": "Could not assemble training data for this request",
        })

    if mode == MODE_ALL:
        lifts = payload.get("lifts") or []
        if not lifts:
            # An empty collection. Not reachable from the app, which seeds the built-ins, but
            # answered the way the client already handles rather than as an error.
            return create_response(200, {
                "session": {"summary": "Add a lift to your collection to build a session from it.",
                            "items": []},
                "nothing_to_recommend": True,
                "note_used": note_allowed,
                "mode": mode,
            })
    else:
        lifts = payload.get("strength", {}).get("lifts", {})
        if not lifts:
            return create_response(422, {
                "error": "Insufficient data",
                "message": "No fundamental lifts found for this user",
            })

    if _is_staging():
        # The payload is the whole product. Logged in staging so it can be diffed against
        # SESSION_GENERATION_INPUTS.md by eye.
        logger.info("Session payload: %s", json.dumps(payload, default=str))

    started = time.time()
    try:
        result = generate_session(
            _load_system_prompt(mode),
            json.dumps(payload, default=str),
            deadline_seconds=_deadline_from(context),
            response_format=ALL_LIFTS_SCHEMA if mode == MODE_ALL else SESSION_SCHEMA,
        )
        session = result.session
        attempts, retry_reason = result.attempts, result.retry_reason
    except GenerationTimeout as e:
        # Expected under load, not an incident. Logged without a stack trace so a slow model
        # does not read as a crash in Sentry, and returned as the same retryable 503 the
        # client already handles.
        elapsed = time.time() - started
        logger.warning("Generation timed out after %.1fs: %s", elapsed, e)
        _finalise(context, user_id, user_context["chips"], raw_note, note_allowed,
                  mod_status, mod_categories, "timeout", elapsed, None,
                  excluded_lifts=user_context["excluded_lifts"], mode=mode)
        return create_response(503, {
            "error": "Generation timed out",
            "message": "Session generation took too long",
            "retryable": True,
        })
    except Exception as e:
        elapsed = time.time() - started
        logger.exception("Generation failed after %.1fs", elapsed)
        _finalise(context, user_id, user_context["chips"], raw_note, note_allowed,
                  mod_status, mod_categories, "failed", elapsed, None,
                  excluded_lifts=user_context["excluded_lifts"],
                  attempts=getattr(e, "generation_attempts", 1), mode=mode)
        # Retryable on purpose: the client's Retry button re-requests from scratch, which is
        # the retry strategy for this endpoint — see openai_client on why there is no loop.
        return create_response(503, {
            "error": "Generation failed",
            "message": str(e),
            "retryable": True,
        })

    elapsed = time.time() - started
    # Instrumented from day one: this number is what decides whether the synchronous design
    # survives contact with the 29s ceiling.
    logger.info("Session generation took %.1fs", elapsed)

    # Resolve BEFORE logging size: compliance counts sets by `set_plan_id`, which only
    # exists once resolution has filled it in.
    resolved_ok = (_resolve_all_response(session, lifts, catalog) if mode == MODE_ALL
                   else _resolve_response(session, lifts, catalog))
    if not resolved_ok:
        _finalise(context, user_id, user_context["chips"], raw_note, note_allowed,
                  mod_status, mod_categories, "invalid", elapsed, session,
                  excluded_lifts=user_context["excluded_lifts"],
                  attempts=attempts, retry_reason=retry_reason, mode=mode)
        return create_response(502, {
            "error": "Invalid generation",
            "message": "Model returned a session referencing unknown lifts or plans",
        })

    _log_size_compliance(session, catalog, mode)

    # "Nothing left to do today" is an answer, not a failure. Flagged explicitly rather
    # than left for the client to infer from an empty array, so the two cases the client
    # must tell apart — no work to recommend, versus items it could not resolve locally —
    # never depend on the same emptiness check.
    #
    # But it is only allowed when the data says so. The model reads `today_coverage`, and
    # this re-checks the same computed verdict rather than trusting that it did: an empty
    # session is the one response a user cannot act on, so it should not be reachable by
    # the model deciding on its own that a day looks finished.
    if not session.get("items"):
        coverage = payload.get("today_coverage", {})
        done = (all_lifts_payload.all_covered(payload) if mode == MODE_ALL
                else payload_builder.all_covered(coverage))
        if done:
            logger.info("Session generation returned no lifts for user %s (all lifts covered)", user_id)
            _finalise(context, user_id, user_context["chips"], raw_note, note_allowed,
                      mod_status, mod_categories, "nothing_to_recommend", elapsed, session,
                      excluded_lifts=user_context["excluded_lifts"],
                      attempts=attempts, retry_reason=retry_reason, mode=mode)
            return create_response(200, {
                "session": session,
                "nothing_to_recommend": True,
                "note_used": note_allowed,
                "mode": mode,
            })

        open_lifts = ([lf["name"] for lf in lifts
                       if not payload["trained_today"].get(lf["ref"], {}).get("covered")]
                      if mode == MODE_ALL
                      else [name for name, lift in coverage.items() if not lift["covered"]])
        logger.warning(
            "Model returned an empty session for user %s with %d lifts still open: %s",
            user_id, len(open_lifts), ", ".join(open_lifts),
        )

        # The model broke a rule, but the user should not pay for it.
        #
        # This fired on a real paying user who switched off three lifts, leaving only
        # Deadlifts and Squats, then said his legs were sore. Step 2 of the prompt told the
        # model to drop both; this branch then rejected the only answer left. He retried four
        # times in 70 seconds and got a 502 every time, while the model had already written a
        # perfectly good explanation. The prompt's Deload rule is the real fix — this is the
        # net underneath it, because models are probabilistic and the client is ALREADY built
        # for the graceful outcome: `SessionDraftService` treats an empty `items` as
        # `nothingToRecommend` and renders the summary in `nothingTodayCard`.
        #
        # Recorded as `empty_absorbed`, NOT `nothing_to_recommend`: the legitimate
        # "everything is covered" case above must stay distinguishable from a model ignoring
        # its instructions, and `invalid` is taken by the branch that still genuinely 502s.
        # A rising count here means the Deload rule is not landing.
        summary = (session.get("summary") or "").strip()
        if summary:
            _finalise(context, user_id, user_context["chips"], raw_note, note_allowed,
                      mod_status, mod_categories, "empty_absorbed", elapsed, session,
                      excluded_lifts=user_context["excluded_lifts"],
                      attempts=attempts, retry_reason=retry_reason, mode=mode)
            return create_response(200, {
                "session": session,
                "nothing_to_recommend": True,
                "note_used": note_allowed,
                "mode": mode,
            })

        # No lifts AND no explanation is genuinely unusable — the card would render blank,
        # which is worse than an error the user can retry.
        _finalise(context, user_id, user_context["chips"], raw_note, note_allowed,
                  mod_status, mod_categories, "invalid", elapsed, session,
                  excluded_lifts=user_context["excluded_lifts"],
                  attempts=attempts, retry_reason=retry_reason, mode=mode)
        return create_response(502, {
            "error": "Invalid generation",
            "message": "Model returned no lifts while work remains for today",
        })

    _finalise(context, user_id, user_context["chips"], raw_note, note_allowed,
              mod_status, mod_categories, "ok", elapsed, session,
              excluded_lifts=user_context["excluded_lifts"],
              attempts=attempts, retry_reason=retry_reason, mode=mode)

    # One boolean, no reason code. "Flagged" and "we could not check" are both "couldn't be
    # used" to the user, and a reason code would only tell someone probing the filter which
    # of the two they hit.
    return create_response(200, {"session": session, "note_used": note_allowed, "mode": mode})


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    http_method = event.get("httpMethod")
    path = event.get("path", "")

    authorizer = event.get("requestContext", {}).get("authorizer") or {}
    user_id = authorizer.get("userId") or authorizer.get("principalId")

    if not user_id:
        return create_response(401, {"error": "Unauthorized", "message": "Missing user context"})

    set_sentry_user(user_id)
    logger.info("Sessions request: %s %s for user %s", http_method, path, user_id)

    if http_method == "POST" and path.endswith("/sessions/generate"):
        return generate(event, user_id, context)

    return create_response(404, {"error": "Not found", "message": f"No route for {http_method} {path}"})
