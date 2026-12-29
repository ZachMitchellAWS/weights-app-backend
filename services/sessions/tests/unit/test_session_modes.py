"""
Unit tests for session modes: request parsing, All Lifts selection and payload assembly, and
resolving the model's refs back to ids. Nothing here touches AWS or OpenAI.

To run (alone — other services also have a top-level `utils` package):
    pytest services/sessions/tests/unit -v
"""

import json
import os
import sys
import types
from datetime import date
from pathlib import Path

lambda_path = Path(__file__).parent.parent.parent / "lambda"
sys.path.insert(0, str(lambda_path))
for name in [m for m in sys.modules if m in ("utils", "handlers")
             or m.startswith("utils.") or m.startswith("handlers.")]:
    del sys.modules[name]  # another service's `utils` may already be imported

os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-1")

# sentry_sdk ships in the Lambda layer, not the dev virtualenv.
try:
    import sentry_sdk  # noqa: F401
except ImportError:
    _sdk = types.ModuleType("sentry_sdk")
    _sdk.init = _sdk.capture_exception = _sdk.set_user = lambda *a, **k: None
    _integrations = types.ModuleType("sentry_sdk.integrations")
    _aws = types.ModuleType("sentry_sdk.integrations.aws_lambda")
    _aws.AwsLambdaIntegration = lambda *a, **k: None
    sys.modules.update({"sentry_sdk": _sdk, "sentry_sdk.integrations": _integrations,
                        "sentry_sdk.integrations.aws_lambda": _aws})

from utils import all_lifts_payload as alp  # noqa: E402
from utils import payload_builder as pb  # noqa: E402
from handlers import sessions  # noqa: E402

TODAY = date(2026, 12, 22)
CATALOG = [
    {"id": "plan-standard", "ref": "p1", "name": "Standard",
     "sequence": ["easy", "easy", "moderate", "hard", "near_max", "progress"], "description": ""},
    {"id": "plan-maint", "ref": "p2", "name": "Maintenance",
     "sequence": ["moderate", "moderate", "moderate"], "description": ""},
]


def ex(ex_id, name, custom=False, load="Barbell", movement="Push"):
    return {"exerciseItemId": ex_id, "name": name, "isCustom": custom,
            "loadType": load, "movementType": movement}


def lift_set(set_id, ex_id, created, weight, reps, baseline=False):
    s = {"liftSetId": set_id, "exerciseId": ex_id, "createdDatetime": created,
         "createdUtcOffsetSeconds": 0, "weight": weight, "reps": reps}
    if baseline:
        s["isBaselineSet"] = True
    return s


def e1rm(set_id, ex_id, created, value):
    return {"liftSetId": set_id, "exerciseId": ex_id, "createdDatetime": created, "value": value}


# ---------------------------------------------------------------------------
# Mode parsing
# ---------------------------------------------------------------------------


def test_absent_mode_is_tier():
    assert sessions._parse_mode({}) == "tier"
    assert sessions._parse_mode({"mode": None}) == "tier"
    assert sessions._parse_mode({"mode": ""}) == "tier"


def test_known_modes_case_insensitive():
    assert sessions._parse_mode({"mode": "all"}) == "all"
    assert sessions._parse_mode({"mode": " ALL "}) == "all"
    assert sessions._parse_mode({"mode": "tier"}) == "tier"


def test_unknown_mode_rejected():
    assert sessions._parse_mode({"mode": "everything"}) is None
    assert sessions._parse_mode({"mode": 3}) is None


def test_bad_mode_is_400(monkeypatch):
    monkeypatch.setattr(sessions, "_premium_ok", lambda uid: True)
    resp = sessions.generate({"body": json.dumps({"mode": "nope", "set_plan_catalog": []})},
                             "user-1", None)
    assert resp["statusCode"] == 400
    assert "mode" in json.loads(resp["body"])["message"]


def test_all_mode_ignores_excluded_lifts(monkeypatch):
    seen = {}
    monkeypatch.setattr(sessions, "_premium_ok", lambda uid: True)
    monkeypatch.setattr(sessions.moderation, "screen", lambda note: (True, [], "ok"))

    def fake_build(uid, catalog, context):
        seen["context"] = context
        return {"lifts": []}

    monkeypatch.setattr(sessions, "build_all_lifts_payload", fake_build)
    body = {"mode": "all",
            "set_plan_catalog": [{"id": "x", "name": "Standard", "sequence": ["easy"]}],
            "user_context": {"excluded_lifts": ["Squats"], "chips": ["Go heavy"]}}
    resp = sessions.generate({"body": json.dumps(body)}, "user-1", None)

    assert seen["context"]["excluded_lifts"] == []
    assert seen["context"]["chips"] == ["Go heavy"]
    # Empty collection: answered, not an error.
    assert resp["statusCode"] == 200
    payload = json.loads(resp["body"])
    assert payload["nothing_to_recommend"] is True and payload["mode"] == "all"


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def test_select_most_recent_first_and_capped():
    exercises = [ex(f"e{i}", f"Lift {i}") for i in range(30)]
    sets = [lift_set(f"s{i}", f"e{i}", f"2026-12-{(i % 20) + 1:02d}T10:{i:02d}:00Z", 100, 5)
            for i in range(30)]
    chosen, has_history = alp.select_lifts(exercises, sets, [e["exerciseItemId"] for e in exercises])

    assert has_history is True
    assert len(chosen) == alp.MAX_LIFTS
    stamps = [max(s["createdDatetime"] for s in sets if s["exerciseId"] == c["exerciseItemId"])
              for c in chosen]
    assert stamps == sorted(stamps, reverse=True)


def test_select_ignores_sets_for_missing_exercises():
    chosen, has_history = alp.select_lifts(
        [ex("a", "Curl")], [lift_set("s1", "gone", "2026-12-20T10:00:00Z", 50, 8)])
    assert has_history is False  # the only set belongs to a deleted exercise
    assert chosen == []          # Curl is in the library, not in Your Lifts


def test_history_only_counts_your_lifts():
    """Recently trained but not in Your Lifts: never offered."""
    exercises = [ex("a", "Curl"), ex("b", "Pull Ups"), ex("c", "Dips")]
    sets = [lift_set("s1", "a", "2026-12-20T10:00:00Z", 30, 8),
            lift_set("s2", "b", "2026-12-18T10:00:00Z", 0, 8)]
    chosen, has_history = alp.select_lifts(exercises, sets, ["b", "c"])
    assert has_history is True
    assert [c["name"] for c in chosen] == ["Pull Ups"]


def test_history_outside_your_lifts_falls_back_to_group_order():
    exercises = [ex("a", "Curl"), ex("b", "Pull Ups"), ex("c", "Dips")]
    sets = [lift_set("s1", "a", "2026-12-20T10:00:00Z", 30, 8)]
    chosen, has_history = alp.select_lifts(exercises, sets, ["c", "b"])
    assert has_history is False
    assert [c["name"] for c in chosen] == ["Dips", "Pull Ups"]


def test_no_group_history_limited_to_tier_five():
    exercises = [ex("a", "Curl"), ex("d", "Deadlifts")]
    sets = [lift_set("s1", "a", "2026-12-20T10:00:00Z", 30, 8),
            lift_set("s2", "d", "2026-12-10T10:00:00Z", 200, 5)]
    chosen, has_history = alp.select_lifts(exercises, sets, [])
    assert has_history is True
    assert [c["name"] for c in chosen] == ["Deadlifts"]


def test_fallback_is_your_lifts_never_the_library():
    """The reported bug: a fresh account got Bulgarian Split Squats and Ab Wheel Rollouts,
    which were in the 137-exercise library but not in the lifts the user picked."""
    exercises = [
        ex("d", "Deadlifts"), ex("b", "Bench Press"), ex("bss", "Bulgarian Split Squats"),
        ex("ab", "Ab Wheel Rollouts"), ex("pu", "Pull Ups"), ex("su", "Sit-Ups"),
    ]
    chosen, has_history = alp.select_lifts(exercises, [], ["d", "b", "pu", "su", "deleted-id"])
    assert has_history is False
    assert [c["name"] for c in chosen] == ["Deadlifts", "Bench Press", "Pull Ups", "Sit-Ups"]


def test_fallback_without_your_lifts_is_tier_five():
    exercises = [ex("z", "Zercher Squat"), ex("b", "Bench Press"), ex("d", "Deadlifts")]
    chosen, _ = alp.select_lifts(exercises, [], [])
    assert [c["name"] for c in chosen] == ["Deadlifts", "Bench Press"]


def test_fallback_capped():
    exercises = [ex(f"e{i}", f"Lift {i:03d}") for i in range(60)]
    chosen, _ = alp.select_lifts(exercises, [], [e["exerciseItemId"] for e in exercises])
    assert len(chosen) == alp.MAX_LIFTS


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


def _assemble(chosen, sets, rows, has_history=True, context=None):
    return alp.assemble(
        chosen=chosen, has_history=has_history, lift_sets=sets, e1rm_rows=rows,
        props={"bodyweight": 180, "biologicalSex": "male", "weightUnit": "lbs",
               "createdDatetime": "2026-01-01T00:00:00Z"},
        today_local=TODAY, tz_name="UTC", set_plan_catalog=CATALOG,
        user_context=context or {"chips": [], "note": "", "excluded_lifts": ["Squats"]},
        generated_at="2026-12-22T12:00:00Z",
    )


def test_assemble_refs_names_and_tier_only_on_core():
    chosen = [ex("d", "Deadlifts", movement="Hinge"), ex("c", "Cable Curl", load="Cable")]
    sets = [lift_set("s1", "d", "2026-12-20T10:00:00Z", 315, 3),
            lift_set("s2", "c", "2026-12-21T10:00:00Z", 40, 12)]
    rows = [e1rm("s1", "d", "2026-12-20T10:00:00Z", 346.5),
            e1rm("s2", "c", "2026-12-21T10:00:00Z", 56.0)]
    payload = _assemble(chosen, sets, rows)

    by_name = {lf["name"]: lf for lf in payload["lifts"]}
    assert [lf["ref"] for lf in payload["lifts"]] == ["l1", "l2"]
    assert by_name["Deadlifts"]["id"] == "d"
    assert "tier" in by_name["Deadlifts"] and "tier" not in by_name["Cable Curl"]
    assert by_name["Cable Curl"]["load_type"] == "Cable"
    assert by_name["Cable Curl"]["days_since_last_trained"] == 1
    assert by_name["Cable Curl"]["last_sessions"][0]["day"] == "yesterday"
    assert "excluded_lifts" not in payload["user_context"]
    assert payload["mode"] == "all_lifts"


def test_assemble_never_trained_lift_marked_none():
    payload = _assemble([ex("x", "Hack Squat", load="Machine")], [], [], has_history=False)
    lift = payload["lifts"][0]
    assert lift["history"] == "none"
    assert "last_sessions" not in lift and "progress_readiness" not in lift
    assert payload["has_history"] is False


def test_assemble_duplicate_names_get_distinct_refs():
    chosen = [ex("a", "Curl"), ex("b", "Curl")]
    payload = _assemble(chosen, [], [], has_history=False)
    assert [lf["ref"] for lf in payload["lifts"]] == ["l1", "l2"]
    assert [lf["id"] for lf in payload["lifts"]] == ["a", "b"]


def test_assemble_trained_today_and_coverage():
    chosen = [ex("b", "Bench Press"), ex("r", "Cable Row", load="Cable")]
    sets = [lift_set(f"s{i}", "b", f"2026-12-22T10:0{i}:00Z", 135 + 10 * i, 5) for i in range(3)]
    sets.append(lift_set("s9", "r", "2026-12-22T11:00:00Z", 100, 10))
    rows = [e1rm(s["liftSetId"], s["exerciseId"], s["createdDatetime"], 250.0) for s in sets]
    payload = _assemble(chosen, sets, rows)

    assert payload["trained_today"]["l1"]["covered"] is True   # three sets
    assert payload["trained_today"]["l2"]["covered"] is False  # one set
    assert alp.all_covered(payload) is False
    assert payload["recent_training"][0] == {"day": "today", "lifts": {"l1": 3, "l2": 1}}


def test_assemble_respects_ninety_day_window():
    chosen = [ex("o", "Old Lift")]
    sets = [lift_set("s1", "o", "2026-08-01T10:00:00Z", 100, 5)]  # > 90 days before TODAY
    payload = _assemble(chosen, sets, [])
    assert payload["lifts"][0]["history"] == "none"


def test_payload_fits_budget_at_full_size():
    chosen = [ex(f"e{i}", f"Some Fairly Long Custom Lift Name {i}", custom=True) for i in range(25)]
    sets, rows = [], []
    for i in range(25):
        for d in range(1, 22, 2):
            for k in range(6):
                sid = f"s{i}-{d}-{k}"
                created = f"2026-12-{d:02d}T10:{k:02d}:00Z"
                sets.append(lift_set(sid, f"e{i}", created, 100 + k * 10, 5))
                rows.append(e1rm(sid, f"e{i}", created, 160.0 + d))
    payload = alp.fit_to_budget(_assemble(chosen, sets, rows))
    assert len(payload["lifts"]) == 25
    assert len(json.dumps(payload, default=str)) <= alp.MAX_PAYLOAD_BYTES


def test_fit_to_budget_trims_least_recent():
    chosen = [ex(f"e{i}", f"Lift {i}") for i in range(5)]
    payload = _assemble(chosen, [], [], has_history=False)
    trimmed = alp.fit_to_budget(payload, max_bytes=len(json.dumps(payload)) - 50)
    assert [lf["ref"] for lf in trimmed["lifts"]] == ["l1", "l2", "l3", "l4"]


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

LIFTS = [{"ref": "l1", "id": "id-dead", "name": "Deadlifts"},
         {"ref": "l2", "id": "id-curl-a", "name": "Curl"},
         {"ref": "l3", "id": "id-curl-b", "name": "Curl"},
         {"ref": "l4", "id": "id-row", "name": "Cable  Row"}]


def item(ref, name, plan_ref="p2", plan_name="Maintenance"):
    return {"exercise_ref": ref, "exercise_name": name, "set_plan_ref": plan_ref,
            "set_plan_name": plan_name, "rationale": "because"}


def test_resolve_by_ref():
    session = {"summary": "s", "items": [item("l1", "Deadlifts", "p1", "Standard"), item("L3", "Curl")]}
    assert sessions._resolve_all_response(session, LIFTS, CATALOG)
    assert [i["exercise_id"] for i in session["items"]] == ["id-dead", "id-curl-b"]
    assert session["items"][0]["set_plan_id"] == "plan-standard"
    assert set(session["items"][0]) == {"exercise_id", "exercise_name", "set_plan_id",
                                        "set_plan_name", "rationale"}


def test_resolve_falls_back_to_unique_name():
    session = {"summary": "s", "items": [item("l9", "cable row")]}
    assert sessions._resolve_all_response(session, LIFTS, CATALOG)
    assert session["items"][0]["exercise_id"] == "id-row"


def test_resolve_rejects_ambiguous_name_fallback():
    session = {"summary": "s", "items": [item("l9", "Curl")]}
    assert not sessions._resolve_all_response(session, LIFTS, CATALOG)


def test_resolve_rejects_unknown_and_duplicates():
    assert not sessions._resolve_all_response(
        {"summary": "s", "items": [item("l9", "Squats")]}, LIFTS, CATALOG)
    assert not sessions._resolve_all_response(
        {"summary": "s", "items": [item("l1", "Deadlifts"), item("l1", "Deadlifts")]},
        LIFTS, CATALOG)
    assert not sessions._resolve_all_response(
        {"summary": "s", "items": [item("l1", "Deadlifts", "p9", "Nope")]}, LIFTS, CATALOG)


# ---------------------------------------------------------------------------
# Tier mode is untouched
# ---------------------------------------------------------------------------


def test_tier_payload_unchanged(monkeypatch):
    """Tier Lifts still builds exactly the payload shape it always has."""
    monkeypatch.setattr(pb, "query_user_properties", lambda uid: {
        "bodyweight": 180, "biologicalSex": "male", "weightUnit": "lbs", "timezone": "UTC",
        "createdDatetime": "2026-01-01T00:00:00Z"})
    monkeypatch.setattr(pb, "query_exercises", lambda uid: [
        ex("id-sq", "Squats"), ex("id-curl", "Cable Curl")])
    monkeypatch.setattr(pb, "query_lift_sets", lambda uid, a, b: [])
    monkeypatch.setattr(pb, "query_estimated_1rm", lambda uid, a, b, ids: [])

    payload = pb.build_payload("u", CATALOG, {"chips": [], "note": "", "excluded_lifts": []})
    assert set(payload) == {
        "generated_at", "account_created", "local_date", "timezone", "weight_unit", "strength",
        "recent_training", "rotation_order", "today_coverage", "date_labels",
        "effort_level_definitions", "set_plan_catalog", "user_context"}
    assert list(payload["strength"]["lifts"]) == ["Squats"]   # never the curl
    assert "mode" not in payload


def test_both_prompts_load():
    tier = sessions._load_system_prompt("tier")
    all_lifts = sessions._load_system_prompt("all")
    assert "five barbell lifts" in tier
    assert "exercise_ref" in all_lifts and tier != all_lifts


# ---------------------------------------------------------------------------
# Tier Lifts without an unlocked tier (untested lifts)
# ---------------------------------------------------------------------------

CORE_IDS = {"Deadlifts": "id-dl", "Squats": "id-sq", "Bench Press": "id-bp",
            "Barbell Rows": "id-row", "Overhead Press": "id-ohp"}


def _tier_payload(monkeypatch, e1rm_by_name):
    """Tier payload for a 180 lb male whose only data is one e1RM row per named lift."""
    monkeypatch.setattr(pb, "query_user_properties", lambda uid: {
        "bodyweight": 180, "biologicalSex": "male", "weightUnit": "lbs", "timezone": "UTC",
        "createdDatetime": "2026-01-01T00:00:00Z"})
    monkeypatch.setattr(pb, "query_exercises", lambda uid: [
        ex(ex_id, name) for name, ex_id in CORE_IDS.items()])
    monkeypatch.setattr(pb, "query_lift_sets", lambda uid, a, b: [])
    rows = [e1rm(f"s-{name}", CORE_IDS[name], "2025-06-01T10:00:00Z", value)
            for name, value in e1rm_by_name.items()]
    monkeypatch.setattr(pb, "query_estimated_1rm", lambda uid, a, b, ids: rows)
    return pb.build_payload("u", CATALOG, {"chips": [], "note": "", "excluded_lifts": []})


def test_no_e1rms_every_lift_untested(monkeypatch):
    payload = _tier_payload(monkeypatch, {})
    lifts = payload["strength"]["lifts"]
    assert set(lifts) == set(CORE_IDS)
    for lift in lifts.values():
        assert lift["untested"] is True
        assert lift["current_e1rm"] is None
        assert "tier" not in lift and "tier_progress" not in lift
    assert payload["strength"]["overall_tier"] == "Untested"


def test_partial_e1rms_overall_ignores_untested(monkeypatch):
    # Deadlift 400 (2.2x, Intermediate), Squat 360 (2.0x, Advanced), Bench 300 (1.67x, Advanced).
    payload = _tier_payload(monkeypatch, {"Deadlifts": 400, "Squats": 360, "Bench Press": 300})
    lifts = payload["strength"]["lifts"]
    assert lifts["Barbell Rows"]["untested"] is True
    assert lifts["Overhead Press"]["untested"] is True
    assert "untested" not in lifts["Deadlifts"]
    assert payload["strength"]["overall_tier"] == "Intermediate"   # not dragged to Novice


def test_all_tested_payload_unchanged(monkeypatch):
    payload = _tier_payload(monkeypatch, {n: 200 for n in CORE_IDS})
    for lift in payload["strength"]["lifts"].values():
        assert "untested" not in lift
        assert list(lift) == ["id", "current_e1rm", "tier", "tier_progress",
                              "days_since_last_trained", "progress_readiness"]
    assert payload["strength"]["overall_tier"] in pb.TIER_ORDER


def test_tier_prompt_forbids_progress_on_untested():
    prompt = sessions._load_system_prompt("tier")
    assert "An `untested` lift never takes a progress plan" in prompt
