"""Assemble the model payload for "All Lifts" mode.

Tier Lifts mode (`payload_builder.build_payload`) is scoped to the five strength-tier lifts and
is left exactly as it was. This module is the second mode: a session built from the user's own
collection, so it lives in its own file and only BORROWS helpers from `payload_builder` —
nothing here can change what Tier Lifts sends.

Which lifts
-----------
Only lifts in the user's **Your Lifts** group (iOS 1.2.4 presents this mode as "Your Lifts" in
Lifts to Consider). Of those, the `MAX_LIFTS` most recently trained in the last `WINDOW_DAYS`
days, newest first. The group can be large, and sending all of it would blow the 29s API
Gateway ceiling (Tier Lifts already sits at a ~16s median for five). Recency is also the honest
filter: a lift with history is one the model can reason about. A lift trained recently but NOT
in Your Lifts is never offered.

None of them trained in that window (new account, or back after three months): the first
`MAX_LIFTS` of Your Lifts in that group's order, no recency involved, each marked
`history: "none"`, so the model builds a starter session rather than inventing a trend. NEVER
the wider exercise library: every account carries all ~137 built-ins, and offering those put
lifts the user never picked into their session. With no Your Lifts group (or an empty one), the
tier five that exist stand in for it, by the same two rules.

Identified by REF
-----------------
Each lift gets a short `ref` ("l1"...). The model returns refs, never names or ids. Custom
lift names are user-typed — two can collide, or differ only in whitespace — so a name is not
an identifier here the way it is for the five canonical lifts.

Compact on purpose
------------------
Tier mode sends 30 days x 5 lifts, every key present. At 25 lifts that scaffold alone would
be 750 empty arrays. Here each lift carries its own summary (last two training days, counts,
readiness), and `recent_training` lists only days that HAD training, over two weeks. The
payload is measured and, past `MAX_PAYLOAD_BYTES`, trimmed from the least recent lift.
"""

import json
import logging
from datetime import date, datetime, timedelta, timezone as dt_timezone

from utils import effort
from utils import payload_builder as pb

logger = logging.getLogger(__name__)

# `ExerciseGroup.yourLiftsId` on the client. Built-in, so the same id for every user.
YOUR_LIFTS_GROUP_ID = "00000000-0000-0000-0002-000000000007"

WINDOW_DAYS = 90
MAX_LIFTS = 25
# Readiness reads the same 30 days Tier Lifts does, so a signal means the same thing in both.
READINESS_DAYS = pb.WINDOW_DAYS
RECENT_TRAINING_DAYS = 14
LAST_SESSIONS = 2
# The heaviest sets of each of those days, in the order they were logged. The warm-ups say
# little; the top of the session is what the model needs to read where the lift stands.
TOP_SETS_PER_SESSION = 3
# The readiness fields that carry meaning for a choice; the rest are counts behind them.
READINESS_FIELDS = ("signal", "last_session_had_progress", "days_since_last_progress",
                    "median_increment")
# ~500 bytes per lift with dense history, so 25 lifts plus a full catalog measures ~16-18 KB.
# The cap is a backstop for an unexpectedly dense account or catalog, not a target.
MAX_PAYLOAD_BYTES = 24_000


# ---------------------------------------------------------------------------
# Selection (pure)
# ---------------------------------------------------------------------------


def select_lifts(exercises: list[dict], lift_sets: list[dict],
                 your_lift_ids: list[str] | None = None,
                 limit: int = MAX_LIFTS) -> tuple[list[dict], bool]:
    """The lifts to offer, in order, and whether they came from real history.

    `exercises` and `lift_sets` must already be filtered to non-deleted rows, and the sets to
    the window. Only Your Lifts members are eligible (the tier five with no group); sets for
    any other exercise, or one the user no longer has, are ignored.
    """
    by_id = {e.get("exerciseItemId"): e for e in exercises if e.get("exerciseItemId")}
    eligible = {e["exerciseItemId"] for e in fallback_lifts(exercises, your_lift_ids or [],
                                                            limit=len(by_id))}

    last_set: dict[str, str] = {}
    for s in lift_sets:
        ex_id = s.get("exerciseId")
        if ex_id not in eligible:
            continue
        created = s.get("createdDatetime") or ""
        if created > last_set.get(ex_id, ""):
            last_set[ex_id] = created

    if last_set:
        # Newest first; id as the tiebreak so the order is stable across requests.
        ordered = sorted(last_set, key=lambda i: (last_set[i], i), reverse=True)
        return [by_id[i] for i in ordered[:limit]], True

    return fallback_lifts(exercises, your_lift_ids or [], limit), False


def fallback_lifts(exercises: list[dict], your_lift_ids: list[str],
                   limit: int = MAX_LIFTS) -> list[dict]:
    """No history: the user's Your Lifts group, in its order; else the tier five that exist."""
    by_id = {e.get("exerciseItemId"): e for e in exercises if e.get("exerciseItemId")}
    chosen, seen = [], set()
    for ex_id in your_lift_ids:
        if ex_id in by_id and ex_id not in seen:
            chosen.append(by_id[ex_id])
            seen.add(ex_id)
    if chosen:
        return chosen[:limit]

    by_name = {(e.get("name") or "").strip(): e for e in exercises}
    return [by_name[n] for n in pb.CORE_EXERCISES if n in by_name][:limit]


def query_your_lift_ids(user_id: str) -> list[str]:
    """Exercise ids in the user's Your Lifts group, in order. Empty if absent or deleted."""
    table = pb._table("GROUPS_TABLE_NAME")
    item = table.get_item(Key={"userId": user_id, "groupId": YOUR_LIFTS_GROUP_ID}).get("Item")
    if not item or item.get("deleted"):
        return []
    return [str(i) for i in item.get("exerciseIds") or []]


# ---------------------------------------------------------------------------
# Assembly (pure)
# ---------------------------------------------------------------------------


def _set_label(weight: float, reps: int, key_effort: str | None) -> str:
    load = "bw" if weight <= 0 else f"{weight:g}"
    text = f"{load}x{reps}"
    return f"{text} {key_effort}" if key_effort else text


def _top_sets(entries: list[dict]) -> list[dict]:
    """The `TOP_SETS_PER_SESSION` heaviest sets (then most reps), kept in logged order."""
    ranked = sorted(range(len(entries)),
                    key=lambda i: (entries[i]["weight"], entries[i]["reps"]), reverse=True)
    keep = sorted(ranked[:TOP_SETS_PER_SESSION])
    return [entries[i] for i in keep]


def assemble(*, chosen: list[dict], has_history: bool, lift_sets: list[dict],
             e1rm_rows: list[dict], props: dict, today_local: date, tz_name: str,
             set_plan_catalog: list[dict], user_context: dict,
             generated_at: str | None = None) -> dict:
    """The full All Lifts payload, from data already fetched. No I/O."""
    bodyweight = effort.to_float(props.get("bodyweight"))
    sex = (props.get("biologicalSex") or "male").lower()
    weight_unit = props.get("weightUnit") or "lbs"

    ref_by_id = {e["exerciseItemId"]: f"l{i + 1}" for i, e in enumerate(chosen)}
    window_start = today_local - timedelta(days=WINDOW_DAYS - 1)
    readiness_start = today_local - timedelta(days=READINESS_DAYS - 1)
    recent_start = today_local - timedelta(days=RECENT_TRAINING_DAYS - 1)

    e1rm_by_set = {r.get("liftSetId"): effort.to_float(r.get("value")) for r in e1rm_rows}
    series = pb._series_by_exercise(e1rm_rows)

    # Every chosen lift's sets, bucketed by local day: {ref: {day_key: [entry, ...]}}.
    by_ref: dict[str, dict[str, list[dict]]] = {ref: {} for ref in ref_by_id.values()}
    for s in lift_sets:
        ref = ref_by_id.get(s.get("exerciseId"))
        if ref is None:
            continue
        local = effort.local_datetime(s)
        if local is None:
            continue
        day = local.date()
        if day < window_start or day > today_local:
            continue

        weight = effort.to_float(s.get("weight"))
        reps = int(effort.to_float(s.get("reps")))
        created = s.get("createdDatetime", "")
        after = e1rm_by_set.get(s.get("liftSetId"), 0.0)
        before = pb._e1rm_before(series.get(s.get("exerciseId"), []), created)
        # Bodyweight-only sets have no e1RM to measure against; carried unclassified.
        key_effort = effort.classify(weight, reps, before, after) if weight > 0 else None

        entry = {"at": local.isoformat(), "effort": key_effort, "weight": weight, "reps": reps}
        if s.get("isBaselineSet"):
            entry["baseline"] = True
        if key_effort == effort.PROGRESS:
            entry["e1rm_before"] = round(before, 1)
            entry["e1rm_after"] = round(after, 1)
        by_ref[ref].setdefault(day.isoformat(), []).append(entry)

    for days in by_ref.values():
        for entries in days.values():
            entries.sort(key=lambda e: e["at"])

    today_key = today_local.isoformat()
    lifts: list[dict] = []
    trained_today: dict[str, dict] = {}

    for exercise in chosen:
        ex_id = exercise["exerciseItemId"]
        ref = ref_by_id[ex_id]
        name = (exercise.get("name") or "").strip()
        days = by_ref[ref]
        day_keys = sorted(days)

        current = pb._current_e1rm(series.get(ex_id, []))
        # `id` travels for the handler, which resolves the model's ref back to it. The model is
        # told to quote the ref and never the id (see the schema in openai_client).
        lift: dict = {"ref": ref, "id": ex_id, "name": name}
        if exercise.get("loadType"):
            lift["load_type"] = exercise["loadType"]
        if exercise.get("movementType"):
            lift["movement_type"] = exercise["movementType"]

        if not day_keys:
            # Only reachable through the no-history fallback, or a lift whose sets all fell
            # outside the window by local-date padding. Either way: nothing to read.
            lift["history"] = "none"
            if current > 0:
                lift["current_e1rm"] = round(current, 1)
            lifts.append(lift)
            continue

        lift["current_e1rm"] = round(current, 1) if current > 0 else None
        lift["days_since_last_trained"] = (today_local - date.fromisoformat(day_keys[-1])).days
        lift["training_days_30d"] = sum(1 for k in day_keys if k >= readiness_start.isoformat())
        lift["training_days_90d"] = len(day_keys)
        lift["last_sessions"] = [
            {
                "day": pb._day_label((today_local - date.fromisoformat(k)).days,
                                     date.fromisoformat(k)),
                "days_ago": (today_local - date.fromisoformat(k)).days,
                "top_sets": [_set_label(e["weight"], e["reps"], e["effort"])
                             for e in _top_sets(days[k])],
            }
            for k in reversed(day_keys[-LAST_SESSIONS:])
        ]

        if current > 0:
            # Same function, same 30-day window as Tier Lifts. It reads
            # `recent_training[day][name]`, so the ref stands in for the name.
            readiness_window = {
                k: {ref: [e for e in v if e["effort"]]}
                for k, v in days.items() if k >= readiness_start.isoformat()
            }
            readiness = pb._progress_readiness(readiness_window, ref, current, today_local)
            lift["progress_readiness"] = {k: readiness[k] for k in READINESS_FIELDS}

        if name in pb.TIER_THRESHOLDS and current > 0 and bodyweight > 0:
            lift["tier"] = pb.TIER_ORDER[pb._tier_index(name, current, bodyweight, sex)]
            lift["tier_progress"] = round(pb._tier_progress(name, current, bodyweight, sex), 2)

        today_sets = days.get(today_key, [])
        if today_sets:
            progress_today = any(e["effort"] == effort.PROGRESS and not e.get("baseline")
                                 for e in today_sets)
            trained_today[ref] = {
                "sets": len(today_sets),
                "progress_set": progress_today,
                "covered": len(today_sets) >= pb.COVERED_SET_COUNT or progress_today,
            }

        lifts.append(lift)

    recent_training = []
    cursor = today_local
    while cursor >= recent_start:
        key = cursor.isoformat()
        counts = {ref: len(days[key]) for ref, days in by_ref.items() if days.get(key)}
        if counts:
            recent_training.append({
                "day": pb._day_label((today_local - cursor).days, cursor),
                "lifts": counts,
            })
        cursor -= timedelta(days=1)

    return {
        "mode": "all_lifts",
        "generated_at": generated_at or datetime.now(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "account_created": pb._account_age(props, today_local),
        "local_date": today_key,
        "timezone": tz_name,
        "weight_unit": weight_unit,
        "has_history": has_history,
        "lifts": lifts,
        "trained_today": trained_today,
        "recent_training": recent_training,
        "effort_level_definitions": effort.definitions(),
        "set_plan_catalog": set_plan_catalog,
        "user_context": {
            "chips": user_context.get("chips") or [],
            "note": user_context.get("note") or "",
        },
    }


def fit_to_budget(payload: dict, max_bytes: int = MAX_PAYLOAD_BYTES) -> dict:
    """Drop the least recent lifts until the payload fits. Never below one lift."""
    size = len(json.dumps(payload, default=str))
    while size > max_bytes and len(payload["lifts"]) > 1:
        dropped = payload["lifts"].pop()
        ref = dropped["ref"]
        payload["trained_today"].pop(ref, None)
        for day in payload["recent_training"]:
            day["lifts"].pop(ref, None)
        payload["recent_training"] = [d for d in payload["recent_training"] if d["lifts"]]
        size = len(json.dumps(payload, default=str))
    return payload


def all_covered(payload: dict) -> bool:
    """True when every offered lift is done for the day. Mirrors `payload_builder.all_covered`."""
    lifts = payload.get("lifts") or []
    today = payload.get("trained_today") or {}
    return bool(lifts) and all(today.get(lf["ref"], {}).get("covered") for lf in lifts)


# ---------------------------------------------------------------------------
# Build (I/O)
# ---------------------------------------------------------------------------


def build_all_lifts_payload(user_id: str, set_plan_catalog: list[dict], user_context: dict) -> dict:
    props = pb.query_user_properties(user_id)
    today_local, tz_name = pb._today_local(props)
    window_start = today_local - timedelta(days=WINDOW_DAYS - 1)
    start_iso = (window_start - timedelta(days=2)).isoformat()   # pad for offset skew
    end_iso = (today_local + timedelta(days=2)).isoformat()

    exercises = [e for e in pb.query_exercises(user_id) if not e.get("deleted")]
    lift_sets = [s for s in pb.query_lift_sets(user_id, start_iso, end_iso) if not s.get("deleted")]

    # Always read: Your Lifts bounds the choice whether or not there is history.
    chosen, has_history = select_lifts(exercises, lift_sets, query_your_lift_ids(user_id))
    ids = {e["exerciseItemId"] for e in chosen}
    e1rm_rows = [r for r in pb.query_estimated_1rm(user_id, start_iso, end_iso, ids)
                 if not r.get("deleted")]

    payload = assemble(
        chosen=chosen, has_history=has_history, lift_sets=lift_sets, e1rm_rows=e1rm_rows,
        props=props, today_local=today_local, tz_name=tz_name,
        set_plan_catalog=set_plan_catalog, user_context=user_context,
    )
    before = len(payload["lifts"])
    payload = fit_to_budget(payload)
    logger.info(
        "all_lifts_payload lifts=%d trimmed=%d bytes=%d has_history=%s collection=%d",
        len(payload["lifts"]), before - len(payload["lifts"]),
        len(json.dumps(payload, default=str)), has_history, len(exercises),
    )
    return payload
